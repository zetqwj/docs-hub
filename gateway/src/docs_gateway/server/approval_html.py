"""HTML rendering helpers for Owner Passkey Approval & Dashboard UI."""

from __future__ import annotations

import html
from typing import Any

from docs_gateway.core.private_store import ApprovalRequest, PrivateGrant

_WEBAUTHN_SCRIPT = """<script>
function handlePasskeySubmit(event, form) {
  const assertionInput = form.querySelector("input[name='assertion']");
  if (assertionInput && assertionInput.value.trim()) { return true; }
  event.preventDefault();
  signWithPasskey(form, event.submitter || null);
  return false;
}
async function signWithPasskey(form, submitter) {
  const assertionInput = form.querySelector("input[name='assertion']");
  const challengeInput = form.querySelector("input[name='challenge']");
  if (!challengeInput || !window.PublicKeyCredential || !navigator.credentials) {
    alert("Passkey assertion is required.");
    return;
  }
  try {
    const challengeBytes = new TextEncoder().encode(challengeInput.value);
    const cred = await navigator.credentials.get({
      publicKey: { challenge: challengeBytes, userVerification: "required" }
    });
    const sig = new Uint8Array(cred.response.signature);
    assertionInput.value = Array.from(sig, b => b.toString(16).padStart(2, "0")).join("");
    if (submitter && submitter.name) {
      let hidden = form.querySelector("input[type='hidden'][data-submitter='1']");
      if (!hidden) {
        hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.dataset.submitter = "1";
        form.appendChild(hidden);
      }
      hidden.name = submitter.name;
      hidden.value = submitter.value;
    }
    form.submit();
  } catch (err) {
    alert("Passkey verification cancelled or unavailable.");
  }
}
</script>"""


def _render_grants_table(
    active_grants: list[PrivateGrant],
    grant_challenges: dict[str, str],
) -> str:
    rows: list[str] = []
    for g in active_grants:
        ch = grant_challenges.get(g.grant_id, "")
        rows.append(
            f"<tr><td>{html.escape(g.principal_id)}</td>"
            f"<td>{html.escape(g.expires_at)}</td>"
            f"<td><form method='POST' action='/approve/grants/{html.escape(g.grant_id)}/revoke' "
            "onsubmit='return handlePasskeySubmit(event, this)'>"
            f"<input type='hidden' name='challenge' value='{html.escape(ch)}'/>"
            "<input type='text' name='assertion' placeholder='Passkey assertion (auto via WebAuthn)'/> "
            "<button type='submit'>즉시 잠금 (Revoke)</button></form></td></tr>"
        )
    body = "".join(rows) if rows else "<tr><td colspan='3'>활성 승인 없음</td></tr>"
    return (
        "<h2>활성 열람 권한 (1-Click Revoke)</h2>"
        "<table border='1'><thead><tr><th>Bot</th><th>Expires</th><th>Action</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def render_approval_html(
    req: ApprovalRequest,
    active_grants: list[PrivateGrant],
    grant_challenges: dict[str, str],
) -> str:
    """Render Owner Passkey approval HTML with duration buttons and 1-click Revoke."""
    hint_html = (
        f"<p><strong>요청 희망 기간:</strong> {html.escape(req.requested_duration)}</p>"
        if req.requested_duration
        else ""
    )
    grants_html = _render_grants_table(active_grants, grant_challenges)
    return (
        "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        f"<title>Private Notes Owner Approval</title>{_WEBAUTHN_SCRIPT}</head><body>"
        "<h1>개인 서재(_private) 열람 승인</h1>"
        f"<p><strong>요청 봇:</strong> {html.escape(req.principal_id)}</p>"
        f"<p><strong>요청 시각:</strong> {html.escape(req.created_at)}</p>"
        f"<p><strong>대상 경로:</strong> {html.escape(req.target_path)}</p>"
        f"<p><strong>사유:</strong> {html.escape(req.reason)}</p>"
        f"{hint_html}"
        f"<p><strong>상태:</strong> {html.escape(req.status)}</p>"
        f"<form method='POST' action='/approve/{html.escape(req.request_id)}' "
        "onsubmit='return handlePasskeySubmit(event, this)'>"
        f"<input type='hidden' name='challenge' value='{html.escape(req.challenge)}'/>"
        "<label>Passkey Assertion: <input type='text' name='assertion' placeholder='Auto via Passkey'/></label><br/>"
        "<button type='submit' name='duration' value='1h'>1시간</button> "
        "<button type='submit' name='duration' value='24h'>1일</button> "
        "<button type='submit' name='duration' value='3d'>3일</button> "
        "<button type='submit' name='duration' value='7d'>7일</button><br/>"
        "<label>직접 지정 (시간): <input type='number' name='custom_hours' min='1' max='720'/></label> "
        "<label>직접 지정 (일): <input type='number' name='custom_days' min='1' max='30'/></label> "
        "<button type='submit'>직접 지정 승인</button></form>"
        f"{grants_html}</body></html>"
    )


def render_owner_dashboard_html(
    pending_requests: list[ApprovalRequest],
    active_grants: list[PrivateGrant],
    grant_challenges: dict[str, str],
    audit_entries: list[dict[str, Any]],
) -> str:
    """Render bare GET /approve owner dashboard with pending requests, grants, and audit log."""
    pending_rows = []
    for r in pending_requests:
        pending_rows.append(
            f"<tr><td><a href='/approve/{html.escape(r.request_id)}'>{html.escape(r.request_id)}</a></td>"
            f"<td>{html.escape(r.principal_id)}</td>"
            f"<td>{html.escape(r.reason)}</td>"
            f"<td>{html.escape(r.created_at)}</td></tr>"
        )
    pending_body = "".join(pending_rows) if pending_rows else "<tr><td colspan='4'>대기 중인 요청 없음</td></tr>"
    audit_rows = [
        f"<tr><td>{html.escape(str(a['ts']))}</td><td>{html.escape(str(a['event']))}</td>"
        f"<td>{html.escape(str(a['principal_id']))}</td><td>{html.escape(str(a['decision']))}</td></tr>"
        for a in audit_entries[:20]
    ]
    audit_body = "".join(audit_rows) if audit_rows else "<tr><td colspan='4'>감사 로그 없음</td></tr>"
    grants_html = _render_grants_table(active_grants, grant_challenges)
    return (
        "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        f"<title>Owner Approval Dashboard</title>{_WEBAUTHN_SCRIPT}</head><body>"
        "<h1>Docs Gateway 오너 승인 대시보드</h1>"
        "<h2>대기 중인 열람 요청</h2>"
        "<table border='1'><thead><tr><th>Request</th><th>Bot</th><th>Reason</th><th>Created</th></tr></thead>"
        f"<tbody>{pending_body}</tbody></table>"
        f"{grants_html}"
        "<h2>최근 감사 로그</h2>"
        "<table border='1'><thead><tr><th>Time</th><th>Event</th><th>Principal</th><th>Decision</th></tr></thead>"
        f"<tbody>{audit_body}</tbody></table></body></html>"
    )
