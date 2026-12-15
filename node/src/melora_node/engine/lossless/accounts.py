"""Optional first-party official account connectors (Tidal OAuth Device Code, Qobuz, Deezer) backed by OS Keyring."""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import httpx

from ...auth import ProviderCredentialStore
from ..media import _validate_public_http_url
from .resolver import ResolvedTrackIds

TIDAL_AUTH_URL = "https://auth.tidal.com/v1/oauth2"
TIDAL_API_URL = "https://api.tidal.com/v1"
# Standard public Tidal TV/device OAuth client ID (non-secret public client identifier for device code flow)
TIDAL_PUBLIC_CLIENT_ID = "zU4XHVVkc2tDPo4t"


class OfficialAccountPool:
    """Resolves lossless streams using optional user-signed-in Tidal, Qobuz, or Deezer accounts in OS Keyring."""

    def __init__(
        self,
        cred_store: ProviderCredentialStore | None = None,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.store = cred_store or ProviderCredentialStore()
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(
            timeout=httpx.Timeout(18.0, connect=6.0),
            follow_redirects=True,
            headers={"User-Agent": "MeloraNode/3.0"},
        )

    def close(self) -> None:
        if self._owns_http:
            try:
                self._http.close()
            except Exception:
                pass

    # ── Account Connection Helpers (Called by Sidecar API) ─────────────────

    def start_tidal_device_auth(self) -> dict[str, Any]:
        """Initiate Tidal OAuth 2.0 Device Authorization flow."""
        resp = self._http.post(
            f"{TIDAL_AUTH_URL}/device_authorization",
            data={
                "client_id": TIDAL_PUBLIC_CLIENT_ID,
                "scope": "r_usr w_usr w_sub",
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return {
            "device_code": str(data.get("deviceCode") or ""),
            "user_code": str(data.get("userCode") or ""),
            "verification_uri": str(
                data.get("verificationUriComplete")
                or data.get("verificationUri")
                or "https://link.tidal.com"
            ),
            "expires_in": int(data.get("expiresIn") or 300),
            "interval": int(data.get("interval") or 3),
        }

    def poll_tidal_device_auth(self, device_code: str) -> dict[str, Any]:
        """Poll Tidal OAuth token endpoint; stores token strictly in OS Keyring once authorized."""
        resp = self._http.post(
            f"{TIDAL_AUTH_URL}/token",
            data={
                "client_id": TIDAL_PUBLIC_CLIENT_ID,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "scope": "r_usr w_usr w_sub",
            },
        )
        if resp.status_code == 400:
            err = resp.json() if resp.content else {}
            sub = str(err.get("sub_status") or err.get("error") or "")
            if "authorization_pending" in sub or sub == "1002":
                return {"status": "pending"}
            return {"status": "failed", "error": str(err.get("error_description") or sub or "Denied")}
        resp.raise_for_status()
        token_data = resp.json()
        user_info = token_data.get("user") if isinstance(token_data.get("user"), dict) else {}
        username = str(user_info.get("username") or user_info.get("email") or "Tidal HiFi")
        country = str(user_info.get("countryCode") or "US")
        self.store.save_credentials(
            "tidal",
            {
                "access_token": str(token_data.get("access_token") or ""),
                "refresh_token": str(token_data.get("refresh_token") or ""),
                "expires_at": int(time.time()) + int(token_data.get("expires_in") or 3600),
                "country_code": country,
                "account_label": username,
                "quality": "FLAC 24-bit / 16-bit",
                "connected_at": int(time.time()),
            },
        )
        return {"status": "connected", "account_label": username}

    def connect_qobuz_token(self, auth_token: str, app_id: str, label: str = "") -> dict[str, Any]:
        token = (auth_token or "").strip()
        aid = (app_id or "").strip()
        if not token or not aid:
            raise ValueError("Both Qobuz user auth token and app ID are required.")
        self.store.save_credentials(
            "qobuz",
            {
                "user_auth_token": token,
                "app_id": aid,
                "account_label": (label or "Qobuz Studio").strip()[:64],
                "quality": "FLAC 24-bit / 16-bit",
                "connected_at": int(time.time()),
            },
        )
        return {"status": "connected", "account_label": (label or "Qobuz Studio").strip()[:64]}

    def connect_deezer_arl(self, arl: str, label: str = "") -> dict[str, Any]:
        clean_arl = (arl or "").strip()
        if len(clean_arl) < 32:
            raise ValueError("Deezer ARL token looks too short.")
        self.store.save_credentials(
            "deezer",
            {
                "arl": clean_arl,
                "account_label": (label or "Deezer HiFi").strip()[:64],
                "quality": "FLAC 16-bit / 44.1 kHz",
                "connected_at": int(time.time()),
            },
        )
        return {"status": "connected", "account_label": (label or "Deezer HiFi").strip()[:64]}

    def disconnect(self, provider: str) -> None:
        self.store.delete_credentials(provider)

    # ── Stream Resolution Using Connected Official Accounts ────────────────

    def _resolve_tidal_account(self, tidal_id: str) -> str | None:
        creds = self.store.load_credentials("tidal")
        if not creds or not creds.get("access_token"):
            return None
        access_token = str(creds["access_token"])
        country = str(creds.get("country_code") or "US")
        headers = {"Authorization": f"Bearer {access_token}"}

        for quality in ("LOSSLESS", "HI_RES_LOSSLESS"):
            resp = self._http.get(
                f"{TIDAL_API_URL}/tracks/{tidal_id}/playbackinfopostpaywall",
                params={
                    "countryCode": country,
                    "audioquality": quality,
                    "playbackmode": "STREAM",
                    "assetpresentation": "FULL",
                },
                headers=headers,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            manifest_b64 = data.get("manifest")
            if not isinstance(manifest_b64, str) or not manifest_b64:
                continue
            try:
                decoded = base64.b64decode(manifest_b64).decode("utf-8", errors="ignore")
                manifest = json.loads(decoded)
                urls = manifest.get("urls")
                if isinstance(urls, list) and urls:
                    return _validate_public_http_url(str(urls[0]))
            except Exception:
                continue
        return None

    def _resolve_qobuz_account(self, qobuz_id: str) -> str | None:
        creds = self.store.load_credentials("qobuz")
        if not creds or not creds.get("user_auth_token") or not creds.get("app_id"):
            return None
        resp = self._http.get(
            "https://www.qobuz.com/api.json/0.2/track/getFileUrl",
            params={
                "track_id": qobuz_id,
                "format_id": "6",  # 16-bit / 44.1 kHz FLAC
                "intent": "stream",
            },
            headers={
                "X-App-Id": str(creds["app_id"]),
                "X-User-Auth-Token": str(creds["user_auth_token"]),
            },
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        url = data.get("url")
        return _validate_public_http_url(str(url)) if isinstance(url, str) and url else None

    def resolve_stream_url(self, resolved: ResolvedTrackIds) -> tuple[str, str] | None:
        """Attempt connected official accounts in order; return (direct_flac_url, provider_label)."""
        if resolved.tidal_id:
            try:
                url = self._resolve_tidal_account(resolved.tidal_id)
                if url:
                    return url, "Tidal Account"
            except Exception:
                pass
        if resolved.qobuz_id:
            try:
                url = self._resolve_qobuz_account(resolved.qobuz_id)
                if url:
                    return url, "Qobuz Account"
            except Exception:
                pass
        return None
