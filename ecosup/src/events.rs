use serde_json::{json, Value};

pub fn emit(json: bool, event: &str, mut fields: Value) {
    fields["protocol_version"] = json!(1);
    fields["event"] = json!(event);
    if json {
        println!("{fields}");
    } else if event == "error" {
        eprintln!("{}: {}", fields["code"], fields["message"]);
    } else if event == "download_progress" {
        eprintln!(
            "{}  {} / {} bytes",
            fields["component_id"], fields["downloaded_bytes"], fields["total_bytes"]
        );
    } else {
        println!("{}", serde_json::to_string_pretty(&fields).unwrap());
    }
}
pub fn error(json: bool, err: &anyhow::Error) {
    let message = format!("{err:#}");
    let code = if err.chain().any(|e| {
        e.downcast_ref::<std::io::Error>()
            .and_then(|io| io.raw_os_error())
            == Some(libc::ENOSPC)
    }) {
        "INSUFFICIENT_DISK"
    } else {
        [
            "INSUFFICIENT_DISK",
            "SIGNATURE_INVALID",
            "SELF_CHECK_FAILED",
            "SHA_MISMATCH",
            "NETWORK_UNAVAILABLE",
        ]
        .into_iter()
        .find(|c| message.contains(c))
        .unwrap_or("INSTALL_FAILED")
    };
    emit(
        json,
        "error",
        json!({"code":code,"message":message,"previous_active_preserved":true,"recoverable":code!="SIGNATURE_INVALID"}),
    );
}
