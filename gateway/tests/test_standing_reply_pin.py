from email.utils import getaddresses
from memaix_gateway import server
from memaix_gateway.connectors import mail_accounts
from tests.test_standing_send import w, _Ctx, _EnvelopeSMTP, _capture_envelopes, _first_number, _standing_rows  # noqa: F401
from tests.test_mail_dialog import _ImapBox, _Msg


def test_reply_all_envelope_is_the_audited_list_and_cc_arrives(w, monkeypatch):
    envelopes = _capture_envelopes(w, monkeypatch)
    monkeypatch.setattr(mail_accounts, "smtp_send",
                        lambda acl, ts, u, p, label, msg: (w.sent.append(msg), _EnvelopeSMTP().send_message(msg)))
    w.boxes["imap:memaix"] = _ImapBox([_Msg("1", from_="kund@example.com",
                                            to=('"x@evil.se" <a@box.se>', "A@box.se", "shared@memaix.se"),
                                            cc=("cy@box.se", "CY@box.se"))])
    ctx = _Ctx("s1")
    server.email_reply(_first_number(ctx), "Hej", reply_all=True, ctx=ctx)
    envelope = envelopes[-1]
    detail = _standing_rows()[-1]["detail"]
    assert len({a.lower() for a in envelope}) == len(envelope)
    assert f"{len(envelope)} mottagare" in detail
    assert all(a in detail for a in envelope)
    assert "cy@box.se" in [a.lower() for a in envelope]
