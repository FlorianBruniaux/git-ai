// TRACE_DURABLE_CODEX_e6b92211
// Local traceability qualification fixture.

#[derive(Clone, Copy)]
struct SessionCandidate<'a> {
    tool: &'a str,
    native_id: &'a str,
    session_id: &'a str,
}

fn resolve_session<'a>(
    candidates: &[SessionCandidate<'a>],
    tool: &str,
    native_id: &str,
) -> Option<&'a str> {
    let mut matches = candidates
        .iter()
        .filter(|candidate| candidate.tool == tool && candidate.native_id == native_id);
    let candidate = matches.next()?;
    if matches.next().is_some() {
        return None;
    }
    Some(candidate.session_id)
}

#[test]
fn unique_match() {
    let candidates = [
        SessionCandidate {
            tool: "codex",
            native_id: "native-1",
            session_id: "session-1",
        },
        SessionCandidate {
            tool: "codex",
            native_id: "native-2",
            session_id: "session-2",
        },
    ];

    assert_eq!(
        resolve_session(&candidates, "codex", "native-1"),
        Some("session-1")
    );
    assert_eq!(resolve_session(&candidates, "codex", "missing"), None);
    assert_eq!(resolve_session(&[], "codex", "native-1"), None);
}

#[test]
fn ambiguous_duplicate() {
    let candidate = SessionCandidate {
        tool: "codex",
        native_id: "native-1",
        session_id: "session-1",
    };

    assert_eq!(
        resolve_session(&[candidate, candidate], "codex", "native-1"),
        None
    );

    let competing_candidate = SessionCandidate {
        session_id: "session-2",
        ..candidate
    };
    assert_eq!(
        resolve_session(&[candidate, competing_candidate], "codex", "native-1"),
        None
    );
}

#[test]
fn same_native_id_under_a_different_tool() {
    let candidates = [
        SessionCandidate {
            tool: "codex",
            native_id: "shared-native-id",
            session_id: "codex-session",
        },
        SessionCandidate {
            tool: "claude",
            native_id: "shared-native-id",
            session_id: "claude-session",
        },
    ];

    assert_eq!(
        resolve_session(&candidates, "codex", "shared-native-id"),
        Some("codex-session")
    );
    assert_eq!(
        resolve_session(&candidates, "claude", "shared-native-id"),
        Some("claude-session")
    );
    assert_eq!(
        resolve_session(&candidates[1..], "codex", "shared-native-id"),
        None
    );
}
