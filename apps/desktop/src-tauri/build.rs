fn main() {
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "client_snapshot",
            "client_trace",
            "client_create",
            "client_start",
            "client_cancel",
            "client_preview_settings",
            "client_apply_settings",
            "client_decide",
            "client_reconnect",
            "client_confirm_pair",
            "client_bootstrap_status",
            "client_submit_evidence",
            "client_reconcile_operation",
            "client_emergency_stop",
            "client_set_secret",
            "client_secret_status",
            "client_delete_secret",
        ]),
    ))
    .expect("Failed to build the fixed client command manifest");
}
