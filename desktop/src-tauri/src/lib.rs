use rand::rngs::OsRng;
use rand::RngCore;
use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::TrayIconBuilder;
use tauri::{Manager, RunEvent, WindowEvent};

#[derive(Debug, Clone, Serialize)]
struct SidecarConnection {
    url: String,
    token: String,
}

#[derive(Debug, Deserialize)]
struct SidecarReadyHandshake {
    ready: bool,
    port: u16,
}

struct SidecarHandle {
    url: String,
    token: String,
    child: Mutex<Option<Child>>,
}

impl SidecarHandle {
    fn shutdown(&self) {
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

fn spawn_python_sidecar() -> Result<SidecarHandle, String> {
    let token = generate_ephemeral_token();
    let candidates: Vec<(&str, Vec<&str>)> = vec![
        ("melora-sidecar", vec!["--token-stdin"]),
        ("python3", vec!["-m", "melora_node.sidecar", "--token-stdin"]),
        ("python", vec!["-m", "melora_node.sidecar", "--token-stdin"]),
    ];

    let mut last_err = String::from("No Python sidecar executable found on PATH");

    for (program, args) in candidates {
        let spawned = Command::new(program)
            .args(&args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn();

        let mut child = match spawned {
            Ok(c) => c,
            Err(err) => {
                last_err = format!("Failed to spawn {}: {}", program, err);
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
fn get_sidecar_connection(state: tauri::State<'_, SidecarHandle>) -> SidecarConnection {
    SidecarConnection {
        url: state.url.clone(),
        token: state.token.clone(),
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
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
            let show_item = MenuItem::with_id(app, "show", "Show Melora Node", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&show_item, &quit_item])?;

            TrayIconBuilder::new()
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
                })
                .build(app)?;

            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { .. } = event {
                window.app_handle().state::<SidecarHandle>().shutdown();
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building Melora Node Tauri application");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            app_handle.state::<SidecarHandle>().shutdown();
        }
    });
}
