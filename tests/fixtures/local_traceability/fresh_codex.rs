// TRACE_FRESH_CODEX_ffc498b0

#[derive(Debug, PartialEq, Eq)]
pub struct Session<'a> {
    pub tool: &'a str,
    pub native_id: &'a str,
}

pub fn resolve_session<'a>(
    candidates: &'a [Session<'_>],
    tool: &str,
    native_id: &str,
) -> Option<&'a Session<'a>> {
    let mut matches = candidates
        .iter()
        .filter(|session| session.tool == tool && session.native_id == native_id);
    let session = matches.next()?;
    if matches.next().is_some() {
        None
    } else {
        Some(session)
    }
}

#[test]
fn unique_match_resolves() {
    let candidates = [
        Session {
            tool: "codex",
            native_id: "session-1",
        },
        Session {
            tool: "codex",
            native_id: "session-2",
        },
    ];
    assert_eq!(
        resolve_session(&candidates, "codex", "session-1"),
        Some(&candidates[0])
    );
    assert_eq!(resolve_session(&candidates, "codex", "absent"), None);
    assert_eq!(resolve_session(&[], "codex", "session-1"), None);
}

#[test]
fn duplicate_matches_are_ambiguous() {
    let candidates = [
        Session {
            tool: "codex",
            native_id: "session-1",
        },
        Session {
            tool: "codex",
            native_id: "session-1",
        },
    ];
    assert_eq!(resolve_session(&candidates, "codex", "session-1"), None);
}

#[test]
fn same_id_under_different_tool_is_distinct() {
    let candidates = [
        Session {
            tool: "claude",
            native_id: "session-1",
        },
        Session {
            tool: "codex",
            native_id: "session-1",
        },
    ];
    assert_eq!(
        resolve_session(&candidates, "codex", "session-1"),
        Some(&candidates[1])
    );
    assert_eq!(
        resolve_session(&candidates, "claude", "session-1"),
        Some(&candidates[0])
    );
    assert_eq!(resolve_session(&candidates, "other", "session-1"), None);
}
