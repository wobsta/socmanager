from __future__ import annotations

import datetime
from pathlib import Path
import smtplib
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from socmanager.helpers.sepa import (
    PAIN_008_NS,
    SepaCreditor,
    SepaDirectDebitTx,
    build_pain008_xml,
    default_collection_date,
    mask_iban,
)
from socmanager.models import Instance, Member, Recording, Subscription, Tag
from socmanager.seed import make_german_iban

from .conftest import set_auth_cookie

VM_NOTES_DIR = Path("/home/wobsta/notes")
NS = {"p": PAIN_008_NS}


def test_sepa_helper_collection_date_mask_and_validation():
    # Thursday + 2 days = Saturday -> rolled to Monday!
    assert default_collection_date(datetime.date(2026, 12, 10)) == datetime.date(
        2026, 12, 14
    )
    # Monday + 2 days = Wednesday
    assert default_collection_date(datetime.date(2026, 12, 7)) == datetime.date(
        2026, 12, 9
    )

    assert mask_iban("DE14 7315 0000 0030 2096 05") == "DE14…9605"
    assert mask_iban("SHORT") == "SHORT"

    cred = SepaCreditor(
        name="Schwäbischer Oratorienchor e.V.",
        iban="DE14731500000030209605",
        bic="BYLADEM1MLM",
        creditor_id="DE95ZZZ00001496812",
    )
    valid_tx = SepaDirectDebitTx(
        end_to_end_id="m7-abo",
        mandate_id="m7-abo",
        signature_date=datetime.date(2026, 4, 28),
        amount_eur=50,
        debtor_name="Clara Sängerin",
        debtor_iban=make_german_iban(101),
        debtor_bic="BYLADEM1MLM",
        remittance_info="soc m7-abo",
    )

    with pytest.raises(ValueError, match="Unsupported SEPA sequence type"):
        build_pain008_xml(
            msg_id="soc cd",
            seq_tp="FNAL",
            collection_date=datetime.date(2026, 12, 30),
            creditor=cred,
            transactions=[valid_tx],
        )

    with pytest.raises(ValueError, match="without transactions"):
        build_pain008_xml(
            msg_id="soc cd",
            seq_tp="OOFF",
            collection_date=datetime.date(2026, 12, 30),
            creditor=cred,
            transactions=[],
        )

    bad_tx = SepaDirectDebitTx(
        end_to_end_id="m7-abo",
        mandate_id="m7-abo",
        signature_date=datetime.date(2026, 4, 28),
        amount_eur=50,
        debtor_name="Clara Sängerin",
        debtor_iban="",
        debtor_bic="BYLADEM1MLM",
        remittance_info="soc m7-abo",
    )
    with pytest.raises(ValueError, match="Incomplete debtor bank details"):
        build_pain008_xml(
            msg_id="soc cd abo frst",
            seq_tp="FRST",
            collection_date=datetime.date(2026, 12, 30),
            creditor=cred,
            transactions=[bad_tx],
        )


@pytest.mark.skipif(
    not (VM_NOTES_DIR / "recording_20251228_anon.xml").is_file(),
    reason="Optional VM reference XMLs outside repository not present",
)
@pytest.mark.parametrize(
    "xml_filename",
    [
        "recording_20251228_anon.xml",
        "subscription_frst_20251228_anon.xml",
        "subscription_rcur_20251228_anon.xml",
    ],
)
def test_pain008_byte_exact_against_vm_reference_xmls(xml_filename: str):
    """Verify 1:1 byte-exact roundtrip against anonymized 2025 StarMoney SEPA files."""
    raw_bytes = (VM_NOTES_DIR / xml_filename).read_bytes()
    root = ET.fromstring(raw_bytes)

    msg_id = root.findtext("p:CstmrDrctDbtInitn/p:GrpHdr/p:MsgId", namespaces=NS)
    cre_dt = root.findtext("p:CstmrDrctDbtInitn/p:GrpHdr/p:CreDtTm", namespaces=NS)
    pmt_inf = root.find("p:CstmrDrctDbtInitn/p:PmtInf", NS)
    assert msg_id and cre_dt and pmt_inf is not None

    seq_tp = pmt_inf.findtext("p:PmtTpInf/p:SeqTp", namespaces=NS)
    coll_dt = pmt_inf.findtext("p:ReqdColltnDt", namespaces=NS)
    assert seq_tp and coll_dt

    creditor = SepaCreditor(
        name=pmt_inf.findtext("p:Cdtr/p:Nm", namespaces=NS) or "",
        iban=pmt_inf.findtext("p:CdtrAcct/p:Id/p:IBAN", namespaces=NS) or "",
        bic=pmt_inf.findtext("p:CdtrAgt/p:FinInstnId/p:BIC", namespaces=NS) or "",
        creditor_id=(
            pmt_inf.findtext(
                "p:CdtrSchmeId/p:Id/p:PrvtId/p:Othr/p:Id", namespaces=NS
            )
            or ""
        ),
    )

    txs: list[SepaDirectDebitTx] = []
    for tx_el in pmt_inf.findall("p:DrctDbtTxInf", NS):
        amt_str = tx_el.findtext("p:InstdAmt", namespaces=NS) or "0.00"
        sig_str = (
            tx_el.findtext("p:DrctDbtTx/p:MndtRltdInf/p:DtOfSgntr", namespaces=NS)
            or ""
        )
        txs.append(
            SepaDirectDebitTx(
                end_to_end_id=tx_el.findtext("p:PmtId/p:EndToEndId", namespaces=NS)
                or "",
                mandate_id=(
                    tx_el.findtext("p:DrctDbtTx/p:MndtRltdInf/p:MndtId", namespaces=NS)
                    or ""
                ),
                signature_date=datetime.date.fromisoformat(sig_str),
                amount_eur=int(amt_str.split(".")[0]),
                debtor_name=tx_el.findtext("p:Dbtr/p:Nm", namespaces=NS) or "",
                debtor_iban=tx_el.findtext("p:DbtrAcct/p:Id/p:IBAN", namespaces=NS)
                or "",
                debtor_bic=(
                    tx_el.findtext("p:DbtrAgt/p:FinInstnId/p:BIC", namespaces=NS) or ""
                ),
                remittance_info=tx_el.findtext("p:RmtInf/p:Ustrd", namespaces=NS) or "",
            )
        )

    rebuilt = build_pain008_xml(
        msg_id=msg_id,
        seq_tp=seq_tp,
        collection_date=datetime.date.fromisoformat(coll_dt),
        creditor=creditor,
        transactions=txs,
        created_at=datetime.datetime.fromisoformat(cre_dt),
    )
    assert rebuilt == raw_bytes


def test_admin_recordings_end_to_end_renewals_sepa_xml_prenotify_and_cleanup(
    make_app, db_session: Session, soc_world: dict, monkeypatch: pytest.MonkeyPatch
):
    inst: Instance = soc_world["instance"]
    admin_m: Member = soc_world["admin"]
    clara: Member = soc_world["member"]
    johannes: Member = soc_world["verein"]
    miriam: Member = soc_world["nopw"]
    peri_tag: Tag = soc_world["tags"]["nachtliedperi"]
    gerontius_tag: Tag = soc_world["tags"]["Gerontius"]

    # 1. Existing subscriber (Johannes, joined 2024, paid 2024 + 2025 -> eligible for 2026 20€ renewal)
    iban_johannes = make_german_iban(7001)
    johannes.subscription_active = True
    johannes.subscription_holder = "Johannes Kontoinhaber-Geheim"
    johannes.subscription_iban = iban_johannes
    johannes.subscription_bic = "BYLADEM1MLM"
    db_session.add(
        Subscription(
            member_id=johannes.id,
            amount=50,
            created=datetime.datetime(2024, 10, 11, 9, 30),
            payed=datetime.datetime(2024, 12, 30, 12, 0),
        )
    )
    db_session.add(
        Subscription(
            member_id=johannes.id,
            amount=20,
            created=datetime.datetime(2025, 12, 20, 10, 0),
            payed=datetime.datetime(2025, 12, 30, 12, 0),
        )
    )

    # 2. Complimentary subscriber ("Tonmeister": subscription_active=True, NO IBAN -> must be skipped!)
    tonmeister = Member(
        gender="male",
        firstname="Toni",
        lastname="Tonmeister",
        email="toni@example.invalid",
        email_private=False,
        birthday_private=False,
        subscription_active=True,
        subscription_holder=None,
        subscription_iban=None,
        subscription_bic=None,
        instance_id=inst.id,
        instance_order="",
    )
    inst.append_member(tonmeister)

    # 3. New 2026 FRST subscriber (Clara, 50€ open) + open single recording purchase on nachtliedperi (10€)
    iban_clara = make_german_iban(7002)
    clara.subscription_active = True
    clara.subscription_holder = "Clara Kontoinhaberin-Geheim"
    clara.subscription_iban = iban_clara
    clara.subscription_bic = "BYLADEM1MLM"
    clara.email = "clara@example.invalid, clara.zweit@example.invalid"
    db_session.add(
        Subscription(
            member_id=clara.id,
            amount=50,
            created=datetime.datetime(2026, 4, 28, 19, 30),
            payed=None,
        )
    )
    iban_rec_open = make_german_iban(7003)
    db_session.add(
        Recording(
            member_id=clara.id,
            tag_id=peri_tag.id,
            account_holder="Clara Einzelkauf-Geheim",
            account_iban=iban_rec_open,
            account_bic="BYLADEM1MLM",
            amount=10,
            created=datetime.datetime(2026, 12, 2, 17, 45),
            payed=None,
        )
    )

    # 4. Ended subscriber (Miriam, subscription_active=False, paid >14 days ago -> eligible for bank cleanup)
    iban_miriam_old = make_german_iban(7004)
    miriam.subscription_active = False
    miriam.subscription_holder = "Miriam Alt-Inhaberin"
    miriam.subscription_iban = iban_miriam_old
    miriam.subscription_bic = "BYLADEM1MLM"
    db_session.add(
        Subscription(
            member_id=miriam.id,
            amount=50,
            created=datetime.datetime(2025, 3, 10, 10, 0),
            payed=datetime.datetime.now() - datetime.timedelta(days=30),
        )
    )

    # 5. Two settled single recordings: one >14 days old (cleanable) and one 3 days old (must NOT be wiped yet!)
    iban_settled_old = make_german_iban(7005)
    iban_settled_recent = make_german_iban(7006)
    rec_old = Recording(
        member_id=johannes.id,
        tag_id=gerontius_tag.id,
        account_holder="Johannes Alt-Einzelkauf",
        account_iban=iban_settled_old,
        account_bic="BYLADEM1MLM",
        amount=10,
        created=datetime.datetime(2025, 11, 1, 12, 0),
        payed=datetime.datetime.now() - datetime.timedelta(days=20),
    )
    rec_recent = Recording(
        member_id=miriam.id,
        tag_id=gerontius_tag.id,
        account_holder="Miriam Frisch-Bezahlt",
        account_iban=iban_settled_recent,
        account_bic="BYLADEM1MLM",
        amount=10,
        created=datetime.datetime.now() - datetime.timedelta(days=5),
        payed=datetime.datetime.now() - datetime.timedelta(days=3),
    )
    db_session.add_all([rec_old, rec_recent])
    db_session.commit()

    app = make_app(DEV=False)
    c = app.test_client()
    set_auth_cookie(app, c, admin_m)

    # A) Verify overview page renders & NEVER leaks any IBAN, BIC, or account-holder string in HTML
    overview_html = c.get("/member/admin/recordings.html?year=2026").get_data(
        as_text=True
    )
    # Complimentary Tonmeister account (no IBAN / no Subscription rows) is excluded from counter
    assert "2 aktive Abos" in overview_html
    assert "3 aktive Abos" not in overview_html
    assert ",00 €" not in overview_html
    assert ",00&nbsp;€" in overview_html
    assert "text-end text-nowrap" in overview_html
    assert 'formaction="/member/admin/recordings/mark-paid.html"' in overview_html
    for secret_bank_str in (
        iban_johannes,
        iban_clara,
        iban_rec_open,
        iban_miriam_old,
        iban_settled_old,
        iban_settled_recent,
        "BYLADEM1MLM",
        "Kontoinhaber-Geheim",
        "Kontoinhaberin-Geheim",
        "Einzelkauf-Geheim",
    ):
        assert secret_bank_str not in overview_html

    # Placeholder admin routes also render for admin
    for admin_route in (
        "/member/admin/members.html",
        "/member/admin/tags.html",
        "/member/admin/tickets.html",
        "/member/admin/circulars.html",
        "/member/admin/links.html",
        "/member/admin/photos.html",
        "/member/admin/member/changes.html",
    ):
        assert c.get(admin_route).status_code == 200
    assert c.get("/member/admin/").headers["Location"].endswith(
        "/member/admin/members.html"
    )

    # B) Generate 2026 renewals -> creates exactly 1 renewal (for Johannes; skips Tonmeister & 2026 FRST Clara)
    r_ren = c.post(
        "/member/admin/recordings/renewals.html",
        data={"billing_year": "2026"},
        follow_redirects=True,
    )
    assert r_ren.status_code == 200
    assert "1 Jahresbeiträge à 20 €" in r_ren.get_data(as_text=True)

    # Running renewals a second time is idempotent (0 new rows)
    r_ren2 = c.post(
        "/member/admin/recordings/renewals.html",
        data={"billing_year": "2026"},
        follow_redirects=True,
    )
    assert "liegen bereits alle Jahresbeiträge" in r_ren2.get_data(as_text=True)

    # C) Pre-notification preview & SMTP sending (combines Clara's 50€ FRST + 10€ single recording = 60.00 EUR,
    #    uses personal AW signature, and contains zero IBAN/BIC strings)
    pre_html = c.get(
        "/member/admin/recordings/prenotify.html?collection_date=2026-12-30"
    ).get_data(as_text=True)
    assert "60.00 EUR" in pre_html
    assert f"m{clara.id}-abo" in pre_html
    assert f"m{clara.id}-cd-nachtliedperi" in pre_html
    assert "20261120_schumann_nachtlied_peri" not in pre_html
    assert "Ulmer Straße 248, 86156 Augsburg" in pre_html
    assert iban_clara not in pre_html

    sent_messages = []

    class DummySMTP:
        def __init__(self, host: str):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send_message(self, msg, from_addr=None, to_addrs=None):
            sent_messages.append((msg, from_addr, to_addrs))

    monkeypatch.setattr(smtplib, "SMTP", DummySMTP)
    r_send = c.post(
        "/member/admin/recordings/prenotify.html",
        data={"collection_date": "2026-12-30"},
        follow_redirects=True,
    )
    assert r_send.status_code == 200
    assert len(sent_messages) == 2  # Clara (combined 60€) + Johannes (20€ RCUR)
    clara_mail = next(t for t in sent_messages if "clara@example.invalid" in t[2])
    assert clara_mail[2] == ["clara@example.invalid", "clara.zweit@example.invalid"]

    # D) Export all 3 SEPA XML batches and verify mandate IDs, DtOfSgntr, CtrlSum, and bank details
    r_xml_rec = c.post(
        "/member/admin/recordings/sepa.xml",
        data={"collection_date": "2026-12-30", "download_batch": "recording"},
    )
    assert r_xml_rec.status_code == 200
    assert r_xml_rec.mimetype == "application/xml"
    rec_root = ET.fromstring(r_xml_rec.get_data())
    assert (
        rec_root.findtext(
            "p:CstmrDrctDbtInitn/p:PmtInf/p:DrctDbtTxInf/p:DrctDbtTx/p:MndtRltdInf/p:MndtId",
            namespaces=NS,
        )
        == f"m{clara.id}-cd-nachtliedperi"
    )
    assert (
        rec_root.findtext(
            "p:CstmrDrctDbtInitn/p:PmtInf/p:DrctDbtTxInf/p:DbtrAcct/p:Id/p:IBAN",
            namespaces=NS,
        )
        == iban_rec_open
    )

    r_xml_rcur = c.post(
        "/member/admin/recordings/sepa.xml",
        data={"collection_date": "2026-12-30", "download_batch": "rcur"},
    )
    assert r_xml_rcur.status_code == 200
    rcur_root = ET.fromstring(r_xml_rcur.get_data())
    # RCUR DtOfSgntr MUST be the earliest subscription date (2024-10-11), not 2026!
    assert (
        rcur_root.findtext(
            "p:CstmrDrctDbtInitn/p:PmtInf/p:DrctDbtTxInf/p:DrctDbtTx/p:MndtRltdInf/p:DtOfSgntr",
            namespaces=NS,
        )
        == "2024-10-11"
    )

    r_xml_frst = c.post(
        "/member/admin/recordings/sepa.xml",
        data={"collection_date": "2026-12-30", "download_batch": "frst"},
    )
    assert r_xml_frst.status_code == 200
    frst_root = ET.fromstring(r_xml_frst.get_data())
    assert (
        frst_root.findtext(
            "p:CstmrDrctDbtInitn/p:PmtInf/p:CtrlSum",
            namespaces=NS,
        )
        == "50.00"
    )

    # E) Mark batches paid using the selected collection_date (not datetime.now()!)
    # Missing collection_date is rejected without marking items paid
    r_mp_missing = c.post(
        "/member/admin/recordings/mark-paid.html",
        data={"batch": "frst"},
    )
    assert r_mp_missing.status_code == 302
    assert (
        len(
            db_session.scalars(
                select(Subscription).where(Subscription.payed.is_(None))
            ).all()
        )
        == 2
    )

    target_coll_date = datetime.date.today() + datetime.timedelta(days=5)
    target_coll_str = target_coll_date.isoformat()
    before_time = datetime.datetime.now().time()
    for batch_name in ("frst", "rcur", "recording"):
        r_mp = c.post(
            "/member/admin/recordings/mark-paid.html",
            data={"batch": batch_name, "collection_date": target_coll_str},
        )
        assert r_mp.status_code == 302
        assert f"collection_date={target_coll_str}" in r_mp.headers["Location"]

    open_subs_left = db_session.scalars(
        select(Subscription).where(Subscription.payed.is_(None))
    ).all()
    open_recs_left = db_session.scalars(
        select(Recording).where(Recording.payed.is_(None))
    ).all()
    assert open_subs_left == []
    assert open_recs_left == []

    clara_paid_sub = db_session.scalar(
        select(Subscription).where(Subscription.member_id == clara.id)
    )
    clara_paid_rec = db_session.scalar(
        select(Recording).where(
            Recording.member_id == clara.id, Recording.tag_id == peri_tag.id
        )
    )
    assert clara_paid_sub is not None
    assert clara_paid_rec is not None
    assert clara_paid_sub.payed is not None
    assert clara_paid_rec.payed is not None
    assert clara_paid_sub.payed.date() == target_coll_date
    assert clara_paid_rec.payed.date() == target_coll_date
    # Time component comes from current wall-clock time (not 00:00:00 unless midnight)
    if before_time != datetime.time.min:
        assert clara_paid_sub.payed.time() != datetime.time.min
        assert clara_paid_rec.payed.time() != datetime.time.min

    # F) 14-day bank-data cleanup: wipes ONLY >14-day settled recordings & ended subscriptions!
    c.post("/member/admin/recordings/cleanup.html", data={"target": "recordings"})
    c.post("/member/admin/recordings/cleanup.html", data={"target": "subscriptions"})

    db_session.refresh(rec_old)
    db_session.refresh(rec_recent)
    db_session.refresh(clara_paid_rec)
    db_session.refresh(miriam)
    db_session.refresh(johannes)

    # >14d settled recording wiped to '', ownership row preserved; recent/future-dated recordings untouched!
    assert rec_old.account_iban == ""
    assert rec_old.account_holder == ""
    assert rec_old.account_bic == ""
    assert rec_recent.account_iban == iban_settled_recent
    assert clara_paid_rec.account_iban == iban_rec_open

    # Ended subscriber Miriam (>14d) wiped to None; active subscriber Johannes untouched!
    assert miriam.subscription_iban is None
    assert miriam.subscription_holder is None
    assert miriam.subscription_bic is None
    assert johannes.subscription_iban == iban_johannes
