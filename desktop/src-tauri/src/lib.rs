use serde::Serialize;

#[derive(Debug, Clone, Serialize)]
struct SidecarConnection {
    url: String,
    token: String,
    platform: String,
}

#[cfg(not(any(target_os = "android", target_os = "ios")))]
mod desktop {
    use super::SidecarConnection;
    use rand::rngs::OsRng;
    use rand::RngCore;
    use serde::Deserialize;
    use std::ffi::OsString;
    use std::io::{BufRead, BufReader, Write};
    use std::process::{Child, Command, Stdio};
    use std::sync::Mutex;
    use tauri::menu::{Menu, MenuItem};
    use tauri::tray::TrayIconBuilder;
    use tauri::{Manager, RunEvent, WindowEvent};

    #[cfg(target_os = "windows")]
    use std::os::windows::process::CommandExt;

    #[derive(Debug, Deserialize)]
    struct SidecarReadyHandshake {
        ready: bool,
        port: u16,
    }

    pub struct SidecarHandle {
        pub url: String,
        pub token: String,
        child: Mutex<Option<Child>>,
    }

    impl SidecarHandle {
        pub fn shutdown(&self) {
            if let Ok(mut guard) = self.child.lock() {
                if let Some(mut child) = guard.take() {
                    let _ = child.kill();
                    let _ = child.wait();
                }
            }
        }
    }

    fn generate_ephemeral_token() -> String {
        let mut bytes = [0u8; 32];
        OsRng.fill_bytes(&mut bytes);
        bytes.iter().map(|b| format!("{:02x}", b)).collect()
    }

    fn sidecar_candidates() -> Vec<(OsString, Vec<&'static str>)> {
        let mut candidates: Vec<(OsString, Vec<&'static str>)> = Vec::new();

        // 1. Prefer the PyInstaller-bundled sidecar placed adjacent to the Tauri executable
        if let Ok(exe_path) = std::env::current_exe() {
            if let Some(exe_dir) = exe_path.parent() {
                #[cfg(target_os = "windows")]
                let bundled_name = "melora-sidecar.exe";
                #[cfg(not(target_os = "windows"))]
                let bundled_name = "melora-sidecar";

                let bundled_path = exe_dir.join(bundled_name);
                if bundled_path.is_file() {
                    candidates.push((bundled_path.into_os_string(), vec!["--token-stdin"]));
                }
            }
        }

        // 2. Fallback to PATH binaries / local dev Python environment
        candidates.push((OsString::from("melora-sidecar"), vec!["--token-stdin"]));
        candidates.push((
            OsString::from("python3"),
            vec!["-m", "melora_node.sidecar", "--token-stdin"],
        ));
        candidates.push((
            OsString::from("python"),
            vec!["-m", "melora_node.sidecar", "--token-stdin"],
        ));

        candidates
    }

    fn spawn_python_sidecar() -> Result<SidecarHandle, String> {
        let token = generate_ephemeral_token();
        let candidates = sidecar_candidates();
        let mut last_err = String::from("No Melora Python sidecar executable found");

        for (program, args) in candidates {
            let mut cmd = Command::new(&program);
            cmd.args(&args)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::inherit());

            if let Ok(exe_path) = std::env::current_exe() {
                if let Some(exe_dir) = exe_path.parent() {
                    cmd.env("MELORA_BIN_DIR", exe_dir);
                }
            }

            // Prevent flashing console window on Windows when launching bundled sidecar
            #[cfg(target_os = "windows")]
            cmd.creation_flags(0x08000000);

            let mut child = match cmd.spawn() {
                Ok(c) => c,
                Err(err) => {
                    last_err = format!("Failed to spawn {:?}: {}", program, err);
                    continue;
                }
            };

            if let Some(mut stdin) = child.stdin.take() {
                if let Err(err) = writeln!(stdin, "TOKEN={}", token) {
                    let _ = child.kill();
                    last_err = format!("Failed writing sidecar token: {}", err);
                    continue;
                }
                let _ = stdin.flush();
            }

            let stdout = match child.stdout.take() {
                Some(s) => s,
                None => {
                    let _ = child.kill();
                    last_err = String::from("Sidecar stdout unavailable");
                    continue;
                }
            };

            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            if let Err(err) = reader.read_line(&mut line) {
                let _ = child.kill();
                last_err = format!("Failed reading sidecar handshake: {}", err);
                continue;
            }

            match serde_json::from_str::<SidecarReadyHandshake>(line.trim()) {
                Ok(handshake) if handshake.ready && handshake.port > 0 => {
                    return Ok(SidecarHandle {
                        url: format!("http://127.0.0.1:{}", handshake.port),
                        token,
                        child: Mutex::new(Some(child)),
                    });
                }
                Ok(_) => {
                    let _ = child.kill();
                    last_err = String::from("Sidecar reported invalid readiness handshake");
                }
                Err(err) => {
                    let _ = child.kill();
                    last_err = format!("Invalid sidecar handshake JSON: {}", err);
                }
            }
        }

        Err(last_err)
    }

    #[tauri::command]
    pub fn get_sidecar_connection(state: tauri::State<'_, SidecarHandle>) -> SidecarConnection {
        SidecarConnection {
            url: state.url.clone(),
            token: state.token.clone(),
            platform: String::from("desktop"),
        }
    }

    pub fn run_desktop() {
        let sidecar = spawn_python_sidecar().unwrap_or_else(|err| {
            eprintln!("Melora sidecar unavailable at startup: {}", err);
            SidecarHandle {
                url: String::new(),
                token: String::new(),
                child: Mutex::new(None),
            }
        });

        let app = tauri::Builder::default()
            .plugin(tauri_plugin_dialog::init())
            .plugin(tauri_plugin_opener::init())
            .manage(sidecar)
            .invoke_handler(tauri::generate_handler![get_sidecar_connection])
            .setup(|app| {
                let show_item =
                    MenuItem::with_id(app, "show", "Show Melora Node", true, None::<&str>)?;
                let quit_item = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
                let menu = Menu::with_items(app, &[&show_item, &quit_item])?;

                let mut tray = TrayIconBuilder::new()
                    .menu(&menu)
                    .tooltip("Melora Node v3.0")
                    .on_menu_event(|app, event| match event.id.as_ref() {
                        "show" => {
                            if let Some(win) = app.get_webview_window("main") {
                                let _ = win.show();
                                let _ = win.set_focus();
                            }
                        }
                        "quit" => {
                            app.state::<SidecarHandle>().shutdown();
                            app.exit(0);
                        }
                        _ => {}
                    });

                if let Some(icon) = app.default_window_icon() {
                    tray = tray.icon(icon.clone());
                }

                tray.build(app)?;
                Ok(())
            })
            .on_window_event(|window, event| {
                if let WindowEvent::CloseRequested { .. } = event {
                    window.app_handle().state::<SidecarHandle>().shutdown();
                }
            })
            .build(tauri::generate_context!())
            .expect("error while building Melora Node Tauri desktop application");

        app.run(|app_handle, event| {
            if let RunEvent::Exit = event {
                app_handle.state::<SidecarHandle>().shutdown();
            }
        });
    }
}

#[cfg(any(target_os = "android", target_os = "ios"))]
mod mobile {
    use super::SidecarConnection;

    #[tauri::command]
    pub fn get_sidecar_connection() -> SidecarConnection {
        #[cfg(target_os = "android")]
        let platform = String::from("android");
        #[cfg(target_os = "ios")]
        let platform = String::from("ios");

        SidecarConnection {
            url: String::new(),
            token: String::new(),
            platform,
        }
    }

    pub fn run_mobile() {
        tauri::Builder::default()
            .plugin(tauri_plugin_dialog::init())
            .plugin(tauri_plugin_opener::init())
            .invoke_handler(tauri::generate_handler![get_sidecar_connection])
            .run(tauri::generate_context!())
            .expect("error while running Melora Node mobile application");
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    #[cfg(not(any(target_os = "android", target_os = "ios")))]
    desktop::run_desktop();

    #[cfg(any(target_os = "android", target_os = "ios"))]
    mobile::run_mobile();
}
