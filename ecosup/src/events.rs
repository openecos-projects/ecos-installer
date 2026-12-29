use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fmt;

/// 5-state previous active binding disposition emitted on installer errors/completions.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PreviousActiveState {
    Preserved,
    Replaced,
    Restored,
    Absent,
    Unknown,
}

impl PreviousActiveState {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Preserved => "preserved",
            Self::Replaced => "replaced",
            Self::Restored => "restored",
            Self::Absent => "absent",
            Self::Unknown => "unknown",
        }
    }

    pub fn is_preserved(self) -> bool {
        matches!(self, Self::Preserved | Self::Restored)
    }
}

/// Typed installer error taxonomy (ADR-D7 / Stage B).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InstallerError {
    InsufficientDisk {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    SignatureInvalid {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    ShaMismatch {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    SelfCheckFailed {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    ProtocolMismatch {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    SnapshotMismatch {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    BindingMismatch {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    NetworkUnavailable {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
    InstallFailed {
        detail: String,
        previous_active_state: PreviousActiveState,
    },
}

impl InstallerError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::InsufficientDisk { .. } => "INSUFFICIENT_DISK",
            Self::SignatureInvalid { .. } => "SIGNATURE_INVALID",
            Self::ShaMismatch { .. } => "SHA_MISMATCH",
            Self::SelfCheckFailed { .. } => "SELF_CHECK_FAILED",
            Self::ProtocolMismatch { .. } => "PROTOCOL_MISMATCH",
            Self::SnapshotMismatch { .. } => "SNAPSHOT_MISMATCH",
            Self::BindingMismatch { .. } => "BINDING_MISMATCH",
            Self::NetworkUnavailable { .. } => "NETWORK_UNAVAILABLE",
            Self::InstallFailed { .. } => "INSTALL_FAILED",
        }
    }

    pub fn taxonomy_code(&self) -> &'static str {
        match self {
            Self::InsufficientDisk { .. } => "installer.insufficient_disk",
            Self::SignatureInvalid { .. } => "installer.signature_invalid",
            Self::ShaMismatch { .. } => "installer.sha_mismatch",
            Self::SelfCheckFailed { .. } => "installer.self_check_failed",
            Self::ProtocolMismatch { .. } => "installer.protocol_mismatch",
            Self::SnapshotMismatch { .. } => "installer.snapshot_mismatch",
            Self::BindingMismatch { .. } => "installer.binding_mismatch",
            Self::NetworkUnavailable { .. } => "installer.network_unavailable",
            Self::InstallFailed { .. } => "installer.install_failed",
        }
    }

    pub fn recoverable(&self) -> bool {
        !matches!(
            self,
            Self::SignatureInvalid { .. } | Self::ProtocolMismatch { .. }
        )
    }

    pub fn previous_active_state(&self) -> PreviousActiveState {
        match self {
            Self::InsufficientDisk {
                previous_active_state,
                ..
            }
            | Self::SignatureInvalid {
                previous_active_state,
                ..
            }
            | Self::ShaMismatch {
                previous_active_state,
                ..
            }
            | Self::SelfCheckFailed {
                previous_active_state,
                ..
            }
            | Self::ProtocolMismatch {
                previous_active_state,
                ..
            }
            | Self::SnapshotMismatch {
                previous_active_state,
                ..
            }
            | Self::BindingMismatch {
                previous_active_state,
                ..
            }
            | Self::NetworkUnavailable {
                previous_active_state,
                ..
            }
            | Self::InstallFailed {
                previous_active_state,
                ..
            } => *previous_active_state,
        }
    }

    pub fn detail(&self) -> &str {
        match self {
            Self::InsufficientDisk { detail, .. }
            | Self::SignatureInvalid { detail, .. }
            | Self::ShaMismatch { detail, .. }
            | Self::SelfCheckFailed { detail, .. }
            | Self::ProtocolMismatch { detail, .. }
            | Self::SnapshotMismatch { detail, .. }
            | Self::BindingMismatch { detail, .. }
            | Self::NetworkUnavailable { detail, .. }
            | Self::InstallFailed { detail, .. } => detail,
        }
    }
}

impl fmt::Display for InstallerError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code(), self.detail())
    }
}

impl std::error::Error for InstallerError {}

/// Determine actual 5-state disposition by comparing pre-operation and post-operation active binding identity (P1-N18).
pub fn resolve_previous_active_state(
    before_active_id: Option<&str>,
    after_active_id: Result<Option<&str>, ()>,
    rolled_back: bool,
) -> PreviousActiveState {
    match (before_active_id, after_active_id) {
        (None, Ok(None)) => PreviousActiveState::Absent,
        (None, Ok(Some(_))) => PreviousActiveState::Replaced,
        (Some(prev), Ok(Some(cur))) if prev == cur => {
            if rolled_back {
                PreviousActiveState::Restored
            } else {
                PreviousActiveState::Preserved
            }
        }
        (Some(_), Ok(Some(_))) => PreviousActiveState::Replaced,
        (Some(_), Ok(None)) => PreviousActiveState::Absent,
        (_, Err(())) => PreviousActiveState::Unknown,
    }
}

pub fn is_enospc(err: &anyhow::Error) -> bool {
    err.chain().any(|e| {
        e.downcast_ref::<std::io::Error>()
            .is_some_and(|io| io.raw_os_error() == Some(libc::ENOSPC))
    })
}

pub fn classify_error_with_state(
    err: &anyhow::Error,
    observed_state: PreviousActiveState,
) -> InstallerError {
    if let Some(typed) = err.downcast_ref::<InstallerError>() {
        return typed.clone();
    }
    let message = format!("{err:#}");
    if is_enospc(err) || message.contains("INSUFFICIENT_DISK") {
        return InstallerError::InsufficientDisk {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    if message.contains("SIGNATURE_INVALID") {
        return InstallerError::SignatureInvalid {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    if message.contains("SHA_MISMATCH") {
        return InstallerError::ShaMismatch {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    if message.contains("PROTOCOL_MISMATCH") {
        return InstallerError::ProtocolMismatch {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    if message.contains("SNAPSHOT_MISMATCH") {
        return InstallerError::SnapshotMismatch {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    if message.contains("BINDING_MISMATCH") {
        return InstallerError::BindingMismatch {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    if message.contains("SELF_CHECK_FAILED") {
        return InstallerError::SelfCheckFailed {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    if message.contains("NETWORK_UNAVAILABLE") {
        return InstallerError::NetworkUnavailable {
            detail: message,
            previous_active_state: observed_state,
        };
    }
    InstallerError::InstallFailed {
        detail: message,
        previous_active_state: observed_state,
    }
}

pub fn classify_error(err: &anyhow::Error) -> InstallerError {
    // P1-N18: Never fabricate PreviousActiveState::Preserved when active binding state was not verified.
    classify_error_with_state(err, PreviousActiveState::Unknown)
}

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
    let classified = classify_error(err);
    let prev_state = classified.previous_active_state();
    emit(
        json,
        "error",
        json!({
            "code": classified.code(),
            "taxonomy_code": classified.taxonomy_code(),
            "message": classified.detail(),
            "previous_active_state": prev_state.as_str(),
            "previous_active_preserved": prev_state.is_preserved(),
            "recoverable": classified.recoverable(),
        }),
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disk_full_in_error_chain_stops_retries() {
        #[derive(Debug)]
        struct Wrapped(std::io::Error);
        impl fmt::Display for Wrapped {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                write!(f, "download failed")
            }
        }
        impl std::error::Error for Wrapped {
            fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
                Some(&self.0)
            }
        }
        let error = anyhow::Error::new(Wrapped(std::io::Error::from_raw_os_error(libc::ENOSPC)));
        assert!(is_enospc(&error));
        assert_eq!(classify_error(&error).code(), "INSUFFICIENT_DISK");
    }

    #[test]
    fn classifies_typed_and_string_errors_with_5_state_disposition() {
        let sig = classify_error(&anyhow::anyhow!("SIGNATURE_INVALID: bad ed25519"));
        assert_eq!(sig.code(), "SIGNATURE_INVALID");
        assert_eq!(sig.taxonomy_code(), "installer.signature_invalid");
        assert!(!sig.recoverable());
        // P1-N18: Unobserved errors MUST report Unknown, never fabricated Preserved!
        assert_eq!(sig.previous_active_state(), PreviousActiveState::Unknown);

        assert_eq!(
            resolve_previous_active_state(None, Ok(None), false),
            PreviousActiveState::Absent
        );
        assert_eq!(
            resolve_previous_active_state(Some("sha_old"), Ok(Some("sha_old")), false),
            PreviousActiveState::Preserved
        );
        assert_eq!(
            resolve_previous_active_state(Some("sha_old"), Ok(Some("sha_old")), true),
            PreviousActiveState::Restored
        );
        assert_eq!(
            resolve_previous_active_state(Some("sha_old"), Ok(Some("sha_new")), false),
            PreviousActiveState::Replaced
        );
        assert_eq!(
            resolve_previous_active_state(Some("sha_old"), Err(()), false),
            PreviousActiveState::Unknown
        );

        let typed = InstallerError::SelfCheckFailed {
            detail: "ecc crashed".into(),
            previous_active_state: PreviousActiveState::Restored,
        };
        let wrapped = anyhow::Error::new(typed);
        let classified = classify_error(&wrapped);
        assert_eq!(classified.code(), "SELF_CHECK_FAILED");
        assert_eq!(
            classified.previous_active_state(),
            PreviousActiveState::Restored
        );
        assert!(classified.previous_active_state().is_preserved());
        assert!(!PreviousActiveState::Replaced.is_preserved());
        assert!(!PreviousActiveState::Absent.is_preserved());
        assert!(!PreviousActiveState::Unknown.is_preserved());
    }
}
