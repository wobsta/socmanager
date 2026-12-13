"""Synthetic development database seeder (~700 members, ~300 active, 25-year project history)."""

from __future__ import annotations

import datetime
from decimal import Decimal
from pathlib import Path
import random
import shutil
import string

import click
from flask import Flask, current_app
from PIL import Image
from sqlalchemy import delete, select

from .db import Base, get_engine
from .helpers import iban as iban_helper
from .helpers import passwd as passwd_helper
from .helpers.photos import scan_tag_photos
from .models import (
    Attachment,
    Circular,
    Entrance,
    Instance,
    Link,
    Member,
    Message,
    Newsletter,
    Photo,
    PhotoLabel,
    Recording,
    Subscription,
    Tag,
    member_tag_table,
)
from .password import hash_password_legacy_md5, hash_password_scrypt

# Canonical 46 historical project tags (2002-2026) with descriptions and optional recording slugs
PROJECT_TAGS: tuple[tuple[str, str, str | None], ...] = (
    ("Messias", "Georg Friedrich Händel: Der Messias (Frühjahr 2002)", None),
    ("Requiem", "Wolfgang Amadeus Mozart: Requiem KV 626 (Herbst 2002)", None),
    ("Elias", "Felix Mendelssohn Bartholdy: Elias (Frühjahr 2003)", None),
    ("Alexander", "Georg Friedrich Händel: Das Alexander-Fest (Herbst 2003)", None),
    ("Schoepfung", "Joseph Haydn: Die Schöpfung (Frühjahr 2004)", None),
    ("Dettinger", "Georg Friedrich Händel: Dettinger Te Deum (Herbst 2004)", None),
    ("Paulus", "Felix Mendelssohn Bartholdy: Paulus (Frühjahr 2005)", "paulus"),
    ("Frieden", "Festgottesdienst zum Hohen Friedensfest (August 2005)", None),
    ("hmoll", "Johann Sebastian Bach: Messe in h-Moll (Frühjahr 2006)", "hmoll"),
    ("Peri", "Robert Schumann: Das Paradies und die Peri (Herbst 2006)", "peri"),
    ("Egypt", "Georg Friedrich Händel: Israel in Egypt (Frühjahr 2007)", "egypt"),
    ("Haydnrequiem", "M. Haydn: Requiem / J. S. Bach: Osteroratorium (Herbst 2007)", "haydnrequiem"),
    ("Moses", "Max Bruch: Moses (Frühjahr 2008)", "moses"),
    ("Weihnacht", "Johann Sebastian Bach: Weihnachtsoratorium I-III (Herbst 2008)", "weihnacht"),
    ("Elias2", "Felix Mendelssohn Bartholdy: Elias (Frühjahr 2009)", "elias2"),
    ("Samson", "Georg Friedrich Händel: Samson (Frühjahr 2010)", "samson"),
    ("Brahmsrequiem", "Johannes Brahms: Ein deutsches Requiem (Herbst 2010)", "brahmsrequiem"),
    ("Johannes", "Johann Sebastian Bach: Johannes-Passion (Frühjahr 2011)", "johannes"),
    ("Stabatmater", "Antonín Dvořák: Stabat Mater (Herbst 2011)", "stabatmater"),
    ("Lobgesang", "Felix Mendelssohn Bartholdy: 42. Psalm und Lobgesang (Frühjahr 2012)", "lobgesang"),
    ("Weihnacht2", "Johann Sebastian Bach: Weihnachtsoratorium I, IV-VI (Herbst 2012)", "weihnacht2"),
    ("Maccabaeus", "Georg Friedrich Händel: Judas Maccabaeus (Herbst 2013)", "maccabaeus"),
    ("Matthäus", "Johann Sebastian Bach: Matthäus-Passion (Frühjahr 2014)", "matthaeus"),
    ("Dvorakrequiem", "Antonín Dvořák: Requiem (Herbst 2014)", "dvorakrequiem"),
    ("Belshazzar", "Georg Friedrich Händel: Belshazzar (Frühjahr 2015)", "belshazzar"),
    ("Missasolemnis", "Ludwig van Beethoven: Missa Solemnis (Frühjahr 2016)", "missasolemnis"),
    ("Magnificat", "G. F. Händel: Dixit Dominus / J. S. Bach: Magnificat (Herbst 2016)", "magnificat"),
    ("Homilius", "Gottfried August Homilius: Johannespassion (Frühjahr 2017)", "homilius"),
    ("cmoll", "W. A. Mozart: Große Messe in c-Moll (Herbst 2017)", "cmoll"),
    ("Paulus2", "Felix Mendelssohn Bartholdy: Paulus (Frühjahr 2018)", "paulus2"),
    ("Ludmilla", "Antonín Dvořák: Die heilige Ludmilla (Frühjahr 2019)", "ludmilla"),
    ("Saul", "Georg Friedrich Händel: Saul (Herbst 2019)", "saul"),
    ("Moses2", "Max Bruch: Moses (Frühjahr 2020 – abgesagt)", None),
    ("Haydnstabatmater", "Joseph Haydn: Stabat mater (Herbst 2020 – verschoben)", None),
    ("Charpentier", "Marc-Antoine Charpentier: Te Deum in D (Sommer 2021)", "charpentier"),
    ("Haydnstabatmater2", "Joseph Haydn: Stabat mater (Herbst 2021)", "haydnstabatmater2"),
    ("Messias2", "Georg Friedrich Händel: Der Messias (Frühjahr 2022)", "messias2"),
    ("Laudasion", "Felix Mendelssohn Bartholdy: Psalmen und Lauda Sion (Herbst 2022)", "laudasion"),
    ("Moses3", "Max Bruch: Moses (Frühjahr 2023)", "moses3"),
    ("Solomon", "Georg Friedrich Händel: Solomon (Herbst 2023)", "solomon"),
    ("Verdi", "Giuseppe Verdi: Messa da Requiem (Frühjahr 2024)", "verdi"),
    ("zelenkabach", "J. D. Zelenka: Magnificat / J. S. Bach: WO I-III (Herbst 2024)", "zelenkabach"),
    ("Elias3", "Felix Mendelssohn Bartholdy: Elias (Frühjahr 2025)", "elias3"),
    ("Gerontius", "Edward Elgar: The Dream of Gerontius (Herbst 2025)", "20251123_elgar_gerontius"),
    ("brahmsschubert", "J. Brahms: Schicksalslied / F. Schubert: Messe Es-Dur (Frühjahr 2026)", "20260426_brahms_schubert"),
    ("nachtliedperi", "Robert Schumann: Nachtlied / Das Paradies und die Peri (Herbst 2026)", "20261120_schumann_nachtlied_peri"),
)

FEMALE_FIRST = (
    "Anna", "Barbara", "Birgit", "Brigitte", "Carolin", "christine".capitalize(),
    "Claudia", "Cornelia", "Daniela", "Doris", "Elena", "Elisabeth", "Eva",
    "Franziska", "Gabriele", "Hannah", "Heike", "Helena", "Ingrid", "Johanna",
    "Julia", "Karin", "Katharina", "Katrin", "Kerstin", "Laura", "Lena",
    "Luise", "Magdalena", "Manuela", "Maria", "Martina", "miriam".capitalize(),
    "Monika", "Nadine", "Petra", "Regina", "Renate", "Sabine", "Sandra",
    "Simone", "Sophia", "Stefanie", "Susanne", "Theresa", "Ulrike", "Ursula",
    "Verena", "Veronika",
)

MALE_FIRST = (
    "Alexander", "Andreas", "Benedikt", "Bernhard", "Christian", "Christoph",
    "Daniel", "David", "Dominik", "felix".capitalize(), "Florian", "Franz",
    "Georg", "Gerhard", "Hannes", "Heinrich", "Jakob", "Johannes", "Jonas",
    "Josef", "Julian", "Karl", "Klaus", "Konrad", "Lukas", "Manfred", "Markus",
    "Martin", "Matthias", "Maximilian", "Michael", "Nikolaus", "Oliver",
    "Patrick", "Paul", "Peter", "Philipp", "Rainer", "Reinhard", "Robert",
    "Sebastian", "Simon", "Stefan", "Thomas", "Tobias", "Ulrich", "Wolfgang",
)

LAST_NAMES = (
    "Aigner", "Albrecht", "Bauer", "Baumann", "Beck", "Becker", "Berger",
    "Böhm", "Brandl", "Braun", "Brunner", "Dietrich", "Eberle", "Eder",
    "Engel", "Fischer", "Frank", "Fuchs", "Geiger", "Graf", "Gruber", "Haas",
    "Hahn", "Hartmann", "Heiß", "Hofmann", "Holzer", "Huber", "Jäger",
    "Jung", "Kaiser", "Keller", "Kiefer", "Klein", "Koch", "König", "Kraus",
    "Krüger", "Kuhn", "Lang", "Lehmann", "Lenz", "Lindner", "Lorenz", "Ludwig",
    "Maier", "Mayer", "Mayr", "Meier", "Merk", "Metzger", "Meyer", "Miller",
    "Moser", "Müller", "Neumann", "Pfeiffer", "Rapp", "Richter", "Riedel",
    "Roth", "Schäfer", "Schenk", "Schmid", "Schmidt", "Schmitt", "Schneider",
    "Scholz", "Schreiber", "Schröder", "Schubert", "Schulz", "Schuster",
    "Schwarz", "Seidel", "Seitz", "Sommer", "Stadler", "Steiner", "Strobl",
    "Vogel", "Vogt", "Wagner", "Walter", "Weber", "Weiß", "Werner", "Wimmer",
    "Winkler", "Winter", "Wolf", "Ziegler", "Zimmermann",
)

TOWNS: tuple[tuple[str, str, float, float], ...] = (
    ("86150", "Augsburg", 48.3665, 10.8944),
    ("86152", "Augsburg", 48.3712, 10.8985),
    ("86157", "Augsburg", 48.3592, 10.8651),
    ("86159", "Augsburg", 48.3388, 10.8973),
    ("86161", "Augsburg", 48.3547, 10.9162),
    ("86316", "Friedberg", 48.3554, 10.9806),
    ("86391", "Stadtbergen", 48.3637, 10.8446),
    ("86356", "Neusäß", 48.3958, 10.8312),
    ("86343", "Königsbrunn", 48.2695, 10.8872),
    ("86399", "Bobingen", 48.2736, 10.8351),
    ("86368", "Gersthofen", 48.4258, 10.8732),
    ("86500", "Kutzenhausen", 48.3364, 10.6928),
    ("86830", "Schwabmünchen", 48.1789, 10.7556),
    ("86551", "Aichach", 48.4589, 11.1294),
    ("87700", "Memmingen", 47.9837, 10.1808),
    ("86381", "Krumbach", 48.2428, 10.3631),
)

STREETS = (
    "Mozartstraße", "Bachweg", "Händelstraße", "Beethovenstraße",
    "Schubertweg", "Haydnstraße", "Mendelssohnweg", "Ulrichsplatz",
    "Fuggerstraße", "Maximilianstraße", "Gartenstraße", "Lindenweg",
    "Kirchplatz", "Bahnhofstraße", "Wiesenweg", "Bergstraße",
)


def make_german_iban(account_number: int, blz: str = "73150000") -> str:
    bban = f"{blz}{account_number:010d}"
    reordered = bban + "DE00"
    numeric = reordered
    for idx, ch in enumerate(string.ascii_uppercase):
        numeric = numeric.replace(ch, str(idx + 10))
    check = 98 - (int(numeric) % 97)
    result = f"DE{check:02d}{bban}"
    assert iban_helper.ibanvalid(result, germany_only=True), result
    return result


def _make_sample_pdf(title_text: str, body_text: str) -> bytes:
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    stream = (
        "BT\n"
        "/F1 16 Tf\n"
        "56 770 Td\n"
        f"({esc(title_text)}) Tj\n"
        "/F1 11 Tf\n"
        "0 -28 Td\n"
        f"({esc(body_text)}) Tj\n"
        "ET\n"
    ).encode("latin-1", errors="replace")

    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding /WinAnsiEncoding >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"endstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def seed_database(reset: bool = False) -> dict[str, int]:
    from sqlalchemy.orm import Session

    engine = get_engine()
    with Session(engine) as session:
        existing = session.scalar(select(Instance).where(Instance.name == "soc"))
        if existing is not None and not reset:
            raise click.ClickException(
                "Database already contains instance 'soc'. Pass --reset to recreate synthetic data."
            )

        if reset:
            for tbl in reversed(Base.metadata.sorted_tables):
                session.execute(delete(tbl))
            session.commit()

        rng = random.Random(20011019)
        inst = Instance(
            name=current_app.config["INSTANCE_NAME"],
            sale_temporarily_closed=False,
            bank_transfer_possible=True,
            shipment_possible=True,
            description="Schwäbischer Oratorienchor e.V. (Synthetische Entwicklungsdaten)",
        )
        session.add(inst)
        session.flush()

        tags_by_name: dict[str, Tag] = {}

        def add_tag(
            name: str,
            description: str,
            visible: bool,
            recording: str | None = None,
        ) -> Tag:
            t = Tag(
                name=name,
                description=description,
                visible=visible,
                recording=recording,
                instance_id=inst.id,
                instance_order="",
            )
            inst.append_tag(t)
            tags_by_name[name] = t
            return t

        add_tag("admin", "Administrator", False)
        add_tag("Verein", "Vereinsmitglied", True)
        add_tag("inaktiv", "Inaktives Mitglied", False)
        add_tag("verstorben", "Verstorben", False)

        voice_female = [
            add_tag("Sopran", "Stimmgruppe Sopran", True),
            add_tag("Alt", "Stimmgruppe Alt", True),
        ]
        voice_male = [
            add_tag("Tenor", "Stimmgruppe Tenor", True),
            add_tag("Bass", "Stimmgruppe Bass", True),
        ]

        project_tags: list[Tag] = []
        for tag_name, desc, rec_slug in PROJECT_TAGS:
            project_tags.append(add_tag(tag_name, desc, True, recording=rec_slug))

        session.flush()

        # Build 700 synthetic members: 295 active, 405 inactive (incl. 18 deceased)
        raw_specs: list[dict] = []

        # 4 fixed test accounts with known logins
        admin_salt, admin_pw = hash_password_scrypt("admin")
        md5_salt, md5_pw = hash_password_legacy_md5("mitglied")
        verein_salt, verein_pw = hash_password_scrypt("verein")
        inaktiv_salt, inaktiv_pw = hash_password_scrypt("ehemalig")

        raw_specs.extend(
            [
                {
                    "firstname": "Stefan",
                    "lastname": "Testadmin",
                    "gender": "male",
                    "login": "admin",
                    "salt": admin_salt,
                    "passwd": admin_pw,
                    "active": True,
                    "deceased": False,
                    "is_admin": True,
                    "is_verein": True,
                    "voice": tags_by_name["Tenor"],
                    "start_idx": 0,
                    "end_idx": len(project_tags),
                },
                {
                    "firstname": "Clara",
                    "lastname": "Testmitglied",
                    "gender": "female",
                    "login": "mitglied",
                    "salt": md5_salt,
                    "passwd": md5_pw,
                    "active": True,
                    "deceased": False,
                    "is_admin": False,
                    "is_verein": False,
                    "voice": tags_by_name["Sopran"],
                    "start_idx": 28,
                    "end_idx": len(project_tags),
                },
                {
                    "firstname": "Johannes",
                    "lastname": "Testverein",
                    "gender": "male",
                    "login": "verein",
                    "salt": verein_salt,
                    "passwd": verein_pw,
                    "active": True,
                    "deceased": False,
                    "is_admin": False,
                    "is_verein": True,
                    "voice": tags_by_name["Bass"],
                    "start_idx": 16,
                    "end_idx": len(project_tags),
                },
                {
                    "firstname": "Helga",
                    "lastname": "Testehemalig",
                    "gender": "female",
                    "login": "ehemalig",
                    "salt": inaktiv_salt,
                    "passwd": inaktiv_pw,
                    "active": False,
                    "deceased": False,
                    "is_admin": False,
                    "is_verein": True,
                    "voice": tags_by_name["Alt"],
                    "start_idx": 4,
                    "end_idx": 22,
                },
            ]
        )

        total_target = 700
        active_target = 295  # 3 fixed active above + 292 generated = 295 active
        generated_active = active_target - 3

        for idx in range(total_target - len(raw_specs)):
            is_active = idx < generated_active
            is_deceased = (not is_active) and (idx >= (total_target - len(raw_specs) - 18))
            gender = "female" if rng.random() < 0.60 else "male"
            firstname = rng.choice(FEMALE_FIRST if gender == "female" else MALE_FIRST)
            lastname = rng.choice(LAST_NAMES)
            voice = rng.choice(voice_female if gender == "female" else voice_male)
            if is_active:
                start_idx = rng.randint(0, len(project_tags) - 3)
                end_idx = len(project_tags)
            else:
                start_idx = rng.randint(0, len(project_tags) - 10)
                end_idx = rng.randint(start_idx + 1, len(project_tags) - 5)

            raw_specs.append(
                {
                    "firstname": firstname,
                    "lastname": lastname,
                    "gender": gender,
                    "login": None,
                    "salt": None,
                    "passwd": None,
                    "active": is_active,
                    "deceased": is_deceased,
                    "is_admin": False,
                    "is_verein": is_active and rng.random() < 0.12,
                    "voice": voice,
                    "start_idx": start_idx,
                    "end_idx": end_idx,
                }
            )

        raw_specs.sort(key=lambda s: (s["lastname"].lower(), s["firstname"].lower()))

        active_members: list[Member] = []
        for idx, spec in enumerate(raw_specs, start=1):
            zip_code, city, base_lat, base_lon = rng.choice(TOWNS)
            if spec["login"] == "admin":
                street, zip_code, city = "Maximilianstraße 3", "86150", "Augsburg"
                lat, lon = None, None
            else:
                lat = Decimal(f"{base_lat + rng.uniform(-0.015, 0.015):.6f}")
                lon = Decimal(f"{base_lon + rng.uniform(-0.020, 0.020):.6f}")
                street = f"{rng.choice(STREETS)} {rng.randint(1, 95)}"
            bday = datetime.date(
                rng.randint(1945, 2003), rng.randint(1, 12), rng.randint(1, 28)
            )
            email_slug = f"person{idx:03d}@example.invalid"

            m = Member(
                login=spec["login"],
                salt=spec["salt"],
                passwd=spec["passwd"],
                gender=spec["gender"],
                title="Dr." if rng.random() < 0.08 else None,
                firstname=spec["firstname"],
                lastname=spec["lastname"],
                street=street,
                zip=zip_code,
                city=city,
                lateral=lat,
                longitudinal=lon,
                email=email_slug,
                email_private=rng.random() < 0.25,
                phone=f"0821/{rng.randint(100000, 999999)}",
                birthday=bday,
                birthday_private=rng.random() < 0.35,
                instance_id=inst.id,
                instance_order="",
            )
            inst.append_member(m)

            member_tags: list[Tag] = [spec["voice"]]
            if spec["is_admin"]:
                member_tags.append(tags_by_name["admin"])
            if spec["is_verein"]:
                member_tags.append(tags_by_name["Verein"])
            if not spec["active"]:
                member_tags.append(tags_by_name["inaktiv"])
            if spec["deceased"]:
                member_tags.append(tags_by_name["verstorben"])

            for ptag in project_tags[spec["start_idx"] : spec["end_idx"]]:
                if ptag.name in ("Moses2", "Haydnstabatmater"):
                    if rng.random() < 0.45:
                        member_tags.append(ptag)
                elif rng.random() < 0.68:
                    member_tags.append(ptag)

            m.tags.extend(member_tags)
            if spec["active"]:
                active_members.append(m)

        session.flush()

        # Seed 9 existing RCUR subscribers (joined 2023/2024/2025, already paid up to 2025)
        rcur_candidates = active_members[:9]
        signup_dates = [
            datetime.datetime(2023, 12, 22, 14, 10),
            datetime.datetime(2023, 12, 22, 16, 45),
            datetime.datetime(2024, 2, 24, 11, 20),
            datetime.datetime(2024, 10, 6, 19, 5),
            datetime.datetime(2024, 10, 11, 9, 30),
            datetime.datetime(2024, 10, 14, 20, 15),
            datetime.datetime(2024, 11, 3, 17, 0),
            datetime.datetime(2025, 5, 22, 18, 12),
            datetime.datetime(2025, 12, 8, 21, 0),
        ]
        for acct_idx, (sub_member, sig_dt) in enumerate(
            zip(rcur_candidates, signup_dates), start=1001
        ):
            sub_member.subscription_active = True
            sub_member.subscription_holder = f"{sub_member.firstname} {sub_member.lastname}"
            sub_member.subscription_iban = make_german_iban(acct_idx)
            sub_member.subscription_bic = "BYLADEM1MLM"
            sub_member.subscription_pw = passwd_helper.generate_alphanumeric()

            session.add(
                Subscription(
                    member_id=sub_member.id,
                    amount=50,
                    created=sig_dt,
                    payed=datetime.datetime(sig_dt.year, 12, 30, 12, 0),
                )
            )
            for yr in range(sig_dt.year + 1, 2026):
                session.add(
                    Subscription(
                        member_id=sub_member.id,
                        amount=20,
                        created=datetime.datetime(yr, 12, 20, 10, 0),
                        payed=datetime.datetime(yr, 12, 30, 12, 0),
                    )
                )

        # Seed 2 new 2026 FRST subscribers (50 EUR, open / payed=None)
        for acct_idx, (new_sub, created_dt) in enumerate(
            zip(
                active_members[9:11],
                [
                    datetime.datetime(2026, 4, 28, 19, 30),
                    datetime.datetime(2026, 11, 24, 20, 15),
                ],
            ),
            start=2001,
        ):
            new_sub.subscription_active = True
            new_sub.subscription_holder = f"{new_sub.firstname} {new_sub.lastname}"
            new_sub.subscription_iban = make_german_iban(acct_idx)
            new_sub.subscription_bic = "BYLADEM1MLM"
            new_sub.subscription_pw = passwd_helper.generate_alphanumeric()
            session.add(
                Subscription(
                    member_id=new_sub.id,
                    amount=50,
                    created=created_dt,
                    payed=None,
                )
            )

        # Seed 3 open 2026 single recording purchases (10 EUR, payed=None)
        single_orders = [
            (active_members[12], tags_by_name["Gerontius"], datetime.datetime(2026, 3, 14, 18, 0)),
            (active_members[13], tags_by_name["brahmsschubert"], datetime.datetime(2026, 6, 9, 21, 10)),
            (active_members[12], tags_by_name["nachtliedperi"], datetime.datetime(2026, 12, 2, 17, 45)),
        ]
        for acct_idx, (buyer, rtag, created_dt) in enumerate(single_orders, start=3001):
            session.add(
                Recording(
                    member_id=buyer.id,
                    tag_id=rtag.id,
                    account_holder=f"{buyer.firstname} {buyer.lastname}",
                    account_iban=make_german_iban(acct_idx),
                    account_bic="BYLADEM1MLM",
                    amount=10,
                    created=created_dt,
                    payed=None,
                )
            )

        # Seed 2 settled 2025 recording orders (>14 days ago, bank data ready for cleanup)
        # and 1 recently settled order (<14 days ago, must NOT be offered for cleanup yet)
        settled_orders = [
            (
                active_members[15],
                tags_by_name["zelenkabach"],
                datetime.datetime(2025, 5, 26, 14, 0),
                datetime.datetime(2025, 12, 30, 12, 0),
            ),
            (
                active_members[16],
                tags_by_name["Elias3"],
                datetime.datetime(2025, 10, 26, 18, 30),
                datetime.datetime(2025, 12, 30, 12, 0),
            ),
            (
                active_members[17],
                tags_by_name["Verdi"],
                datetime.datetime.now() - datetime.timedelta(days=10),
                datetime.datetime.now() - datetime.timedelta(days=3),
            ),
        ]
        for acct_idx, (buyer, rtag, created_dt, payed_dt) in enumerate(
            settled_orders, start=4001
        ):
            session.add(
                Recording(
                    member_id=buyer.id,
                    tag_id=rtag.id,
                    account_holder=f"{buyer.firstname} {buyer.lastname}",
                    account_iban=make_german_iban(acct_idx),
                    account_bic="BYLADEM1MLM",
                    amount=10,
                    created=created_dt,
                    payed=payed_dt,
                )
            )

        # Seed 1 ended/cancelled former subscriber (subscription_active=False, last paid >14 days ago,
        # bank details still stored -> ready for bank-data cleanup)
        former_sub = active_members[18]
        former_sub.subscription_active = False
        former_sub.subscription_holder = f"{former_sub.firstname} {former_sub.lastname}"
        former_sub.subscription_iban = make_german_iban(5001)
        former_sub.subscription_bic = "BYLADEM1MLM"
        former_sub.subscription_pw = None
        session.add(
            Subscription(
                member_id=former_sub.id,
                amount=50,
                created=datetime.datetime(2024, 10, 12, 16, 0),
                payed=datetime.datetime(2024, 12, 30, 12, 0),
            )
        )
        session.add(
            Subscription(
                member_id=former_sub.id,
                amount=20,
                created=datetime.datetime(2025, 12, 20, 10, 0),
                payed=datetime.datetime(2025, 12, 30, 12, 0),
            )
        )

        # Seed realistic sample circulars (~47 historical & current circulars across multiple pages)
        historical_circulars: list[Circular] = []
        for tag_name, tag_desc, _rec_slug in PROJECT_TAGS[:-2]:
            year_num = 2010
            for token in tag_desc.replace("(", " ").replace(")", " ").split():
                if len(token) == 4 and token.isdigit():
                    year_num = int(token)
                    break
            if "Frühjahr" in tag_desc:
                month_num, day_num = 1, 14
            elif "Sommer" in tag_desc or "August" in tag_desc:
                month_num, day_num = 5, 18
            else:
                month_num, day_num = 9, 8
            created_dt = datetime.datetime(year_num, month_num, day_num, 18, 0)
            hist_circ = Circular(
                name=f"chorbrief-{tag_name.lower()}",
                title=f"Chorbrief: {tag_desc}",
                html=(
                    f"<h1>Chorbrief: {tag_desc}</h1>\n"
                    "<p>%(salutation)s,</p>\n"
                    f"<p>Informationen und Probentermine zum Projekt <strong>{tag_desc}</strong>.</p>\n"
                    "<p>Herzliche Grüße<br>Stefan Wolitz &amp; der Vorstand</p>"
                ),
                email=f"%(salutation)s,\n\nInformationen zum Projekt {tag_desc}.",
                created=created_dt,
                instance_id=inst.id,
                instance_order="",
            )
            inst.append_circular(hist_circ)
            historical_circulars.append(hist_circ)

        circ_brahms = Circular(
            name="chorbrief-brahmsschubert-2026",
            title="Projekteinladung Brahms Schicksalslied / Schubert Messe Es-Dur",
            html=(
                "<h1>Projekteinladung Frühjahr 2026</h1>\n"
                "<p>%(salutation)s,</p>\n"
                "<p>im Frühjahr 2026 erarbeiten wir Johannes Brahms’ <em>Schicksalslied</em> "
                "und Franz Schuberts große <em>Messe in Es-Dur</em> (Konzert am 26. April 2026 "
                "in Herz Jesu Augsburg).</p>\n"
                "<p>Herzliche Grüße<br>Stefan Wolitz &amp; der Vorstand</p>"
            ),
            email="%(salutation)s,\n\nProjekteinladung Frühjahr 2026 (Brahms / Schubert).",
            created=datetime.datetime(2026, 1, 11, 10, 0),
            instance_id=inst.id,
            instance_order="",
        )
        inst.append_circular(circ_brahms)

        circ_peri = Circular(
            name="chorbrief-nachtliedperi-2026",
            title="Konzertwochenende Schumann Nachtlied / Das Paradies und die Peri",
            html=(
                "<h1>Konzertwochenende Herbst 2026</h1>\n"
                "<p>%(salutation)s,</p>\n"
                "<p>anbei erhältst Du den detaillierten Ablaufplan für die Haupt- und "
                "Generalprobe sowie das Konzert am Freitag, 20. November 2026 in Herz Jesu.</p>\n"
                "<p>Herzliche Grüße<br>André</p>"
            ),
            email="%(salutation)s,\n\nAblaufplan Konzertwochenende Herbst 2026 (Schumann).",
            created=datetime.datetime(2026, 11, 14, 18, 30),
            instance_id=inst.id,
            instance_order="",
        )
        inst.append_circular(circ_peri)

        circ_missa = Circular(
            name="einladung-missasolemnis-2027",
            title="Projekteinladung Missa Solemnis Frühjahr 2027",
            html=(
                "<h1>Projekteinladung Missa Solemnis Frühjahr 2027</h1>\n"
                "<p>%(salutation)s,</p>\n"
                "<p>herzliche Einladung zur Mitwirkung an Ludwig van Beethovens "
                "<em>Missa Solemnis</em> op.&nbsp;123 am Sonntag, 25. April 2027 in der "
                "Kirche Herz Jesu Augsburg.</p>\n"
                "<p>Im Anhang findest Du den Probenplan als PDF sowie die Probentermine "
                "als Kalenderdatei (.ics) zum direkten Import.</p>\n"
                "<p>Herzliche Grüße<br>Stefan Wolitz &amp; André Wobst</p>"
            ),
            email="%(salutation)s,\n\nHerzliche Einladung zur Mitwirkung an Beethovens Missa Solemnis.",
            created=datetime.datetime(2026, 12, 6, 10, 0),
            instance_id=inst.id,
            instance_order="",
        )
        inst.append_circular(circ_missa)
        session.flush()

        att_peri_pdf = Attachment(
            name="ablauf_konzertwochenende_peri_2026.pdf",
            mimetype="application/pdf",
            data=_make_sample_pdf(
                "Schwaebischer Oratorienchor - Konzertwochenende Herbst 2026",
                "Synthetischer Beispiel-Ablaufplan (Schumann: Nachtlied / Das Paradies und die Peri).",
            ),
            circular_id=circ_peri.id,
            circular_order="",
        )
        circ_peri.append_attachment(att_peri_pdf)

        att_missa_pdf = Attachment(
            name="probenplan_missasolemnis_2027.pdf",
            mimetype="application/pdf",
            data=_make_sample_pdf(
                "Schwaebischer Oratorienchor - Probenplan Fruehjahr 2027",
                "Synthetischer Beispiel-Probenplan fuer Beethovens Missa Solemnis (Konzert 25.04.2027).",
            ),
            circular_id=circ_missa.id,
            circular_order="",
        )
        circ_missa.append_attachment(att_missa_pdf)

        ics_bytes = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//Schwaebischer Oratorienchor//socmanager//DE\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:missasolemnis-konzert-2027@schwaebischer-oratorienchor.de\r\n"
            "DTSTAMP:20261206T100000Z\r\n"
            "DTSTART:20270425T170000Z\r\n"
            "DTEND:20270425T190000Z\r\n"
            "SUMMARY:SOC Konzert: Beethoven Missa Solemnis\r\n"
            "LOCATION:Herz Jesu Augsburg\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        ).encode("utf-8")
        att_missa_ics = Attachment(
            name="proben_missasolemnis_2027.ics",
            mimetype="text/calendar",
            data=ics_bytes,
            circular_id=circ_missa.id,
            circular_order="",
        )
        circ_missa.append_attachment(att_missa_ics)
        session.flush()

        fixed_recipients = [
            am for am in active_members if am.login in ("admin", "mitglied", "verein")
        ]
        sample_recipients = list(
            {am.id: am for am in (active_members[:40] + fixed_recipients)}.values()
        )
        for idx_rec, am in enumerate(sample_recipients):
            for h_idx, h_circ in enumerate(historical_circulars):
                # Most circulars are read in email (access_by=None); only some are opened online
                opened_online = (idx_rec + h_idx) % 4 == 0
                session.add(
                    Message(
                        member_id=am.id,
                        circular_id=h_circ.id,
                        access_by="online" if opened_online else None,
                        access_when=(
                            h_circ.created + datetime.timedelta(days=2)
                            if (opened_online and h_circ.created is not None)
                            else None
                        ),
                    )
                )
            session.add(
                Message(
                    member_id=am.id,
                    circular_id=circ_brahms.id,
                    access_by="online",
                    access_when=datetime.datetime(2026, 1, 13, 19, 20),
                )
            )
            session.add(
                Message(
                    member_id=am.id,
                    circular_id=circ_peri.id,
                    access_by="snailmail" if idx_rec % 9 == 4 else "online",
                    access_when=datetime.datetime(2026, 11, 16, 20, 5),
                )
            )
            session.add(
                Message(
                    member_id=am.id,
                    circular_id=circ_missa.id,
                    access_by=None,
                    access_when=None,
                )
            )

        ent = Entrance(
            url="/member/index.html",
            expire=datetime.date.today() + datetime.timedelta(days=30),
            instance_id=inst.id,
            instance_order="",
        )
        inst.append_entrance(ent)
        session.flush()

        clara = session.scalar(select(Member).where(Member.login == "mitglied"))
        if clara is not None:
            session.add(
                Link(
                    uuid="00000000-0000-4000-8000-000000000001",
                    member_id=clara.id,
                    entrance_id=ent.id,
                )
            )

        session.add(
            Newsletter(
                gender="female",
                name="Musterleserin",
                email="newsletter1@example.invalid",
                instance_id=inst.id,
            )
        )

        # Seed demo photo album derived from static/banner.jpg (2400px wide)
        banner_src = Path(app.root_path) / "static" / "banner.jpg"
        peri_tag = tags_by_name.get("nachtliedperi")
        if banner_src.is_file() and peri_tag is not None:
            demo_album_dir = (
                Path(app.config["PHOTO_PATH"])
                / "20261120_schumann_nachtlied_peri"
            )
            demo_album_dir.mkdir(parents=True, exist_ok=True)
            p_full = demo_album_dir / "01_chor_gesamt.jpg"
            if not p_full.is_file():
                shutil.copyfile(banner_src, p_full)
            with Image.open(banner_src) as bim:
                bw, bh = bim.size
                p_left = demo_album_dir / "02_chor_links.jpg"
                if not p_left.is_file():
                    bim.crop((0, 0, int(bw * 0.58), bh)).save(
                        p_left, "JPEG", quality=88
                    )
                p_right = demo_album_dir / "03_chor_rechts.jpg"
                if not p_right.is_file():
                    bim.crop((int(bw * 0.42), 0, bw, bh)).save(
                        p_right, "JPEG", quality=88
                    )

            peri_tag.photopath = str(demo_album_dir.resolve())
            peri_tag.photographer = "SOC Fotoarchiv (Demo)"
            session.flush()
            list(
                scan_tag_photos(
                    session,
                    peri_tag,
                    thumb_root=Path(app.config["THUMB_PATH"]),
                    mid_root=Path(app.config["MID_PATH"]),
                    tile_root=Path(app.config["TILE_PATH"]),
                    thumb_max=int(app.config["THUMB_SIZE"]),
                    mid_max=int(app.config["MID_SIZE"]),
                    tile_size=int(app.config["TILE_SIZE"]),
                )
            )
            first_photo = session.scalar(
                select(Photo).where(
                    Photo.tag_id == peri_tag.id,
                    Photo.name == "01_chor_gesamt.jpg",
                )
            )
            if first_photo is not None and not first_photo.labels:
                session.add_all(
                    [
                        PhotoLabel(
                            photo_id=first_photo.id,
                            left=210,
                            top=48,
                            width=34,
                            height=42,
                            text="Clara Beispiel (Sopran)",
                        ),
                        PhotoLabel(
                            photo_id=first_photo.id,
                            left=465,
                            top=42,
                            width=34,
                            height=42,
                            text="Stefan Musteradmin (Tenor)",
                        ),
                    ]
                )

        session.commit()
        return {
            "members_total": len(raw_specs),
            "members_active": len(active_members),
            "tags_total": len(tags_by_name),
        }


@click.command("seed-db")
@click.option("--reset", is_flag=True, help="Wipe existing tables before seeding synthetic data.")
def seed_db_command(reset: bool) -> None:
    """Populate database with synthetic SOC development data."""
    stats = seed_database(reset=reset)
    click.echo(
        f"Seeded {stats['members_total']} synthetic members "
        f"({stats['members_active']} active) and {stats['tags_total']} tags.\n"
        "Test accounts:\n"
        "  admin / admin       (active admin + Verein, scrypt)\n"
        "  mitglied / mitglied (active choir member, legacy MD5 -> auto-upgrades on login)\n"
        "  verein / verein     (active Verein member, scrypt)\n"
        "  ehemalig / ehemalig (inaktiv -> login blocked)"
    )


def init_app(app: Flask) -> None:
    app.cli.add_command(seed_db_command)
