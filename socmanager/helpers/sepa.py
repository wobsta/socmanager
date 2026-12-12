from __future__ import annotations

from dataclasses import dataclass
import datetime
import xml.etree.ElementTree as ET


PAIN_008_NS = "urn:iso:std:iso:20022:tech:xsd:pain.008.003.02"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
SCHEMA_LOCATION = f"{PAIN_008_NS} pain.008.003.02.xsd"


@dataclass(frozen=True)
class SepaDirectDebitTx:
    end_to_end_id: str
    mandate_id: str
    signature_date: datetime.date
    amount_eur: int
    debtor_name: str
    debtor_iban: str
    debtor_bic: str
    remittance_info: str


@dataclass(frozen=True)
class SepaCreditor:
    name: str
    iban: str
    bic: str
    creditor_id: str


def default_collection_date(today: datetime.date | None = None) -> datetime.date:
    """Return a default SEPA CORE collection date (today + 2 days, rolled past weekend)."""
    base = (today or datetime.date.today()) + datetime.timedelta(days=2)
    while base.weekday() >= 5:  # 5 = Saturday, 6 = Sunday
        base += datetime.timedelta(days=1)
    return base


def mask_iban(iban: str) -> str:
    cleaned = iban.replace(" ", "")
    if len(cleaned) <= 8:
        return cleaned
    return f"{cleaned[:4]}…{cleaned[-4:]}"


def mask_iban_x(iban: str) -> str:
    """Mask an IBAN in 4-char blocks with X placeholders (e.g. 'DEXX XXXX XXXX XXXX XX96 05')."""
    cleaned = "".join(iban.split()).upper()
    if not cleaned:
        return ""
    if len(cleaned) <= 6:
        return "X" * len(cleaned)
    masked = cleaned[:2] + ("X" * (len(cleaned) - 6)) + cleaned[-4:]
    return " ".join(masked[i : i + 4] for i in range(0, len(masked), 4))


def _sub_text(parent: ET.Element, tag: str, text: str, attrib: dict[str, str] | None = None) -> ET.Element:
    elem = ET.SubElement(parent, tag, attrib or {})
    elem.text = text
    return elem


def build_pain008_xml(
    *,
    msg_id: str,
    seq_tp: str,
    collection_date: datetime.date,
    creditor: SepaCreditor,
    transactions: list[SepaDirectDebitTx],
    created_at: datetime.datetime | None = None,
) -> bytes:
    """Build an ISO 20022 pain.008.003.02 SEPA CORE direct debit XML document."""
    if seq_tp not in ("OOFF", "FRST", "RCUR"):
        raise ValueError(f"Unsupported SEPA sequence type: {seq_tp}")
    if not transactions:
        raise ValueError("Cannot generate SEPA XML without transactions.")

    now = created_at or datetime.datetime.now()
    total_eur = sum(tx.amount_eur for tx in transactions)
    tx_count = str(len(transactions))

    doc = ET.Element(
        "Document",
        {
            "xmlns": PAIN_008_NS,
            "xmlns:xsi": XSI_NS,
            "xsi:schemaLocation": SCHEMA_LOCATION,
        },
    )
    initn = ET.SubElement(doc, "CstmrDrctDbtInitn")

    # Group header
    grp_hdr = ET.SubElement(initn, "GrpHdr")
    _sub_text(grp_hdr, "MsgId", msg_id)
    _sub_text(grp_hdr, "CreDtTm", now.strftime("%Y-%m-%dT%H:%M:%S"))
    _sub_text(grp_hdr, "NbOfTxs", tx_count)
    initg_pty = ET.SubElement(grp_hdr, "InitgPty")
    _sub_text(initg_pty, "Nm", creditor.name)

    # Payment information
    pmt_inf = ET.SubElement(initn, "PmtInf")
    _sub_text(pmt_inf, "PmtInfId", msg_id)
    _sub_text(pmt_inf, "PmtMtd", "DD")
    _sub_text(pmt_inf, "BtchBooking", "false")
    _sub_text(pmt_inf, "NbOfTxs", tx_count)
    _sub_text(pmt_inf, "CtrlSum", f"{total_eur:.2f}")

    pmt_tp_inf = ET.SubElement(pmt_inf, "PmtTpInf")
    svc_lvl = ET.SubElement(pmt_tp_inf, "SvcLvl")
    _sub_text(svc_lvl, "Cd", "SEPA")
    lcl_instrm = ET.SubElement(pmt_tp_inf, "LclInstrm")
    _sub_text(lcl_instrm, "Cd", "CORE")
    _sub_text(pmt_tp_inf, "SeqTp", seq_tp)

    _sub_text(pmt_inf, "ReqdColltnDt", collection_date.strftime("%Y-%m-%d"))

    cdtr = ET.SubElement(pmt_inf, "Cdtr")
    _sub_text(cdtr, "Nm", creditor.name)

    cdtr_acct = ET.SubElement(pmt_inf, "CdtrAcct")
    cdtr_acct_id = ET.SubElement(cdtr_acct, "Id")
    _sub_text(cdtr_acct_id, "IBAN", creditor.iban.replace(" ", ""))

    cdtr_agt = ET.SubElement(pmt_inf, "CdtrAgt")
    cdtr_fin = ET.SubElement(cdtr_agt, "FinInstnId")
    _sub_text(cdtr_fin, "BIC", creditor.bic.replace(" ", ""))

    _sub_text(pmt_inf, "ChrgBr", "SLEV")

    cdtr_schme = ET.SubElement(pmt_inf, "CdtrSchmeId")
    schme_id = ET.SubElement(cdtr_schme, "Id")
    prvt_id = ET.SubElement(schme_id, "PrvtId")
    othr = ET.SubElement(prvt_id, "Othr")
    _sub_text(othr, "Id", creditor.creditor_id.replace(" ", ""))
    schme_nm = ET.SubElement(othr, "SchmeNm")
    _sub_text(schme_nm, "Prtry", "SEPA")

    for tx in transactions:
        holder = tx.debtor_name.strip()
        iban = tx.debtor_iban.replace(" ", "")
        bic = tx.debtor_bic.replace(" ", "")
        if not holder or not iban or not bic:
            raise ValueError(
                f"Incomplete debtor bank details for mandate {tx.mandate_id}."
            )

        tx_inf = ET.SubElement(pmt_inf, "DrctDbtTxInf")
        pmt_id = ET.SubElement(tx_inf, "PmtId")
        _sub_text(pmt_id, "EndToEndId", tx.end_to_end_id)
        _sub_text(tx_inf, "InstdAmt", f"{tx.amount_eur:.2f}", {"Ccy": "EUR"})

        dd_tx = ET.SubElement(tx_inf, "DrctDbtTx")
        mndt_inf = ET.SubElement(dd_tx, "MndtRltdInf")
        _sub_text(mndt_inf, "MndtId", tx.mandate_id)
        _sub_text(mndt_inf, "DtOfSgntr", tx.signature_date.strftime("%Y-%m-%d"))

        dbtr_agt = ET.SubElement(tx_inf, "DbtrAgt")
        dbtr_fin = ET.SubElement(dbtr_agt, "FinInstnId")
        _sub_text(dbtr_fin, "BIC", bic)

        dbtr = ET.SubElement(tx_inf, "Dbtr")
        _sub_text(dbtr, "Nm", holder)

        dbtr_acct = ET.SubElement(tx_inf, "DbtrAcct")
        dbtr_acct_id = ET.SubElement(dbtr_acct, "Id")
        _sub_text(dbtr_acct_id, "IBAN", iban)

        ultmt_dbtr = ET.SubElement(tx_inf, "UltmtDbtr")
        _sub_text(ultmt_dbtr, "Nm", holder)

        rmt_inf = ET.SubElement(tx_inf, "RmtInf")
        _sub_text(rmt_inf, "Ustrd", tx.remittance_info)

    ET.indent(doc, space="  ")
    xml_body = ET.tostring(doc, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_body}\n'.encode("utf-8")
