import datetime
from decimal import Decimal, InvalidOperation
import re

from flask_wtf import FlaskForm

try:
    from wtforms import SelectChoice as make_select_choice
except ImportError:  # WTForms < 3.3 fallback
    def make_select_choice(value: str, label: str):  # type: ignore[misc]
        return (value, label)
from wtforms import (
    BooleanField,
    DateField,
    HiddenField,
    IntegerField,
    PasswordField,
    SelectField,
    StringField,
    SubmitField,
    TextAreaField,
)
from wtforms.validators import (
    AnyOf,
    DataRequired,
    EqualTo,
    Length,
    NumberRange,
    Optional,
    ValidationError,
)

from .helpers import iban as iban_helper

EMAIL_PATTERN = re.compile(
    r'^[a-zA-Z0-9!#$%&\\"*=?^\'()|~_\-.+/]+@([a-zA-Z0-9\-]+\.)+[a-zA-Z]{2,8}$'
)


def strip_whitespace(value: str | None) -> str | None:
    if isinstance(value, str):
        return value.strip()
    return value


def strip_email_list(value: str | None) -> str | None:
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",")]
        cleaned = [part for part in parts if part]
        return ", ".join(cleaned) if cleaned else ""
    return value


def validate_email_list(form: FlaskForm, field: StringField) -> None:
    raw = (field.data or "").strip()
    if not raw:
        return
    for addr in raw.split(","):
        if not EMAIL_PATTERN.match(addr.strip()):
            raise ValidationError("Formatfehler in E-Mail-Adresse(n).")


class NewsletterForm(FlaskForm):
    gender = SelectField(
        "Anrede",
        choices=[
            make_select_choice("female", "Frau"),
            make_select_choice("male", "Herr"),
        ],
        validators=[DataRequired(message="Notwendige Angabe.")],
    )
    name = StringField(
        "Nachname",
        filters=[strip_whitespace],
        validators=[DataRequired(message="Notwendige Angabe."), Length(max=200)],
    )
    email = StringField(
        "E-Mail",
        filters=[strip_email_list],
        validators=[
            DataRequired(message="Notwendige Angabe."),
            Length(max=320),
            validate_email_list,
        ],
    )
    submit = SubmitField("Rundschreiben abonnieren")


class NewsletterUnsubscribeForm(FlaskForm):
    remove = HiddenField(
        filters=[strip_whitespace],
        validators=[DataRequired(), Length(max=320)],
    )
    submit = SubmitField("Abbestellen")


class LoginForm(FlaskForm):
    login = StringField(
        "Benutzername",
        filters=[strip_whitespace],
        validators=[DataRequired(message="Notwendige Angabe."), Length(max=200)],
    )
    passwd = PasswordField(
        "Passwort",
        filters=[strip_whitespace],
        validators=[DataRequired(message="Notwendige Angabe."), Length(max=1024)],
    )
    next = HiddenField(validators=[Optional(), Length(max=500)])
    submit = SubmitField("Login")


class LogoutForm(FlaskForm):
    logout = SubmitField("Ausloggen")


class GenerateRenewalsForm(FlaskForm):
    billing_year = IntegerField(
        "Abrechnungsjahr",
        validators=[
            DataRequired(message="Notwendige Angabe."),
            NumberRange(min=2020, max=2100, message="Ungültiges Jahr."),
        ],
    )
    submit = SubmitField("Jahresbeiträge anlegen")


class SepaExportForm(FlaskForm):
    collection_date = DateField(
        "Fälligkeitsdatum (ReqdColltnDt)",
        format="%Y-%m-%d",
        validators=[DataRequired(message="Bitte Fälligkeitsdatum angeben.")],
    )


class MarkPaidForm(FlaskForm):
    collection_date = DateField(
        "Fälligkeitsdatum (ReqdColltnDt)",
        format="%Y-%m-%d",
        validators=[DataRequired(message="Bitte Fälligkeitsdatum angeben.")],
    )
    batch = HiddenField(
        validators=[
            DataRequired(),
            AnyOf(["frst", "rcur", "recording"]),
        ]
    )


class CleanupBankDataForm(FlaskForm):
    target = HiddenField(
        validators=[
            DataRequired(),
            AnyOf(["subscriptions", "recordings"]),
        ]
    )


class SendPrenotifyForm(FlaskForm):
    collection_date = DateField(
        "Fälligkeitsdatum (ReqdColltnDt)",
        format="%Y-%m-%d",
        validators=[DataRequired(message="Bitte Fälligkeitsdatum angeben.")],
    )
    submit = SubmitField("Vorabankündigungen jetzt versenden")


def parse_coord_decimal(
    raw: str | None, *, min_val: int, max_val: int, label: str
) -> Decimal | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned).quantize(Decimal("0.000001"))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"Ungültige Koordinate ({label}).") from exc
    if not (Decimal(min_val) <= dec <= Decimal(max_val)):
        raise ValidationError(f"Koordinate ({label}) außerhalb des gültigen Bereichs.")
    return dec


class MemberDataForm(FlaskForm):
    title = StringField(
        "Titel",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=100)],
    )
    co = StringField(
        "c/o (Adresszusatz)",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=200)],
    )
    street = StringField(
        "Straße und Hausnummer",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=200)],
    )
    zip = StringField(
        "PLZ",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=20)],
    )
    city = StringField(
        "Ort",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=200)],
    )
    lateral = HiddenField(
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=30)],
    )
    longitudinal = HiddenField(
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=30)],
    )
    phone = StringField(
        "Telefon (mehrere möglich)",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=200)],
    )
    email = StringField(
        "E-Mail (mehrere mit Komma getrennt möglich)",
        filters=[strip_email_list],
        validators=[Optional(), Length(max=320), validate_email_list],
    )
    email_private = BooleanField("auf der Chorliste verstecken")
    birthday = DateField(
        "Geburtsdatum",
        format="%Y-%m-%d",
        validators=[
            DataRequired(
                message="Bitte Geburtsdatum angeben (Pflichtangabe für Chorverband)."
            )
        ],
    )
    birthday_private = BooleanField("auf der Chorliste verstecken")
    note = TextAreaField(
        "Notizen (nur intern für die Chorverwaltung)",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=2000)],
    )
    submit = SubmitField("Speichern")

    def validate_birthday(self, field: DateField) -> None:
        d = field.data
        if d is None:
            return
        today = datetime.date.today()
        if not (1900 < d.year < today.year - 10):
            raise ValidationError("Bitte ein gültiges Geburtsdatum angeben.")

    def validate_lateral(self, field: StringField) -> None:
        parse_coord_decimal(field.data, min_val=-90, max_val=90, label="Breitengrad")

    def validate_longitudinal(self, field: StringField) -> None:
        parse_coord_decimal(field.data, min_val=-180, max_val=180, label="Längengrad")


class MemberAccessForm(FlaskForm):
    login = StringField(
        "Benutzername (z. B. E-Mail-Adresse)",
        filters=[strip_whitespace],
        validators=[
            DataRequired(message="Bitte einen Benutzernamen angeben."),
            Length(max=200),
        ],
    )
    old_passwd = PasswordField(
        "Bisheriges Passwort",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=1024)],
    )
    new_passwd = PasswordField(
        "Neues Passwort",
        filters=[strip_whitespace],
        validators=[
            DataRequired(message="Passwort darf nicht leer sein."),
            Length(max=1024),
        ],
    )
    new_passwd2 = PasswordField(
        "Neues Passwort wiederholen",
        filters=[strip_whitespace],
        validators=[
            DataRequired(message="Bitte das neue Passwort wiederholen."),
            EqualTo("new_passwd", message="Die neuen Passwörter stimmen nicht überein."),
        ],
    )
    submit = SubmitField("Speichern")


def normalize_compact_upper(value: str | None) -> str | None:
    if isinstance(value, str):
        return "".join(value.split()).upper()
    return value


class SepaBankDetailsForm(FlaskForm):
    holder = StringField(
        "Kontoinhaber",
        filters=[strip_whitespace],
        validators=[
            DataRequired(message="Bitte den Kontoinhaber angeben."),
            Length(max=200),
        ],
    )
    iban = StringField(
        "IBAN",
        filters=[normalize_compact_upper],
        validators=[
            DataRequired(message="Bitte die IBAN angeben."),
            Length(max=42),
        ],
    )
    bic = StringField(
        "BIC",
        filters=[normalize_compact_upper],
        validators=[
            DataRequired(message="Bitte den BIC angeben."),
            Length(max=20),
        ],
    )

    def validate_iban(self, field: StringField) -> None:
        raw = (field.data or "").strip()
        if raw and not iban_helper.ibanvalid(raw):
            raise ValidationError("Ungültige IBAN – bitte Eingabe prüfen.")

    def validate_bic(self, field: StringField) -> None:
        bic = (field.data or "").strip()
        if not bic:
            return
        if (
            len(bic) not in (8, 11)
            or not bic[:6].isalpha()
            or not bic[6:].isalnum()
        ):
            raise ValidationError(
                "Ungültiger BIC (muss 8 oder 11 Zeichen lang sein)."
            )
        iban_val = (self.iban.data or "").strip()
        if len(iban_val) >= 2 and iban_helper.ibanvalid(iban_val):
            if bic[4:6] != iban_val[:2]:
                raise ValidationError(
                    "Der Ländercode im BIC passt nicht zur angegebenen IBAN."
                )


class SubscriptionOrderForm(SepaBankDetailsForm):
    submit = SubmitField("Aufnahmen-Abo bestellen")


class SubscriptionBankUpdateForm(SepaBankDetailsForm):
    submit = SubmitField("Kontoverbindung speichern")


class SubscriptionCancelForm(FlaskForm):
    confirm_cancel = BooleanField(
        "Ich möchte mein Aufnahmen-Abo verbindlich zum Ende des laufenden Kalenderjahres kündigen.",
        validators=[
            DataRequired(
                message="Bitte bestätige die Kündigung über das Auswahlfeld."
            )
        ],
    )
    note = TextAreaField(
        "Optionale Nachricht an die Chorverwaltung",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=1000)],
    )
    submit = SubmitField("Abo zum Jahresende kündigen")


class SingleRecordingOrderForm(SepaBankDetailsForm):
    recording = SelectField(
        "Aufnahme",
        choices=[],
        validators=[DataRequired(message="Bitte eine Aufnahme auswählen.")],
    )
    submit = SubmitField("Einzelne Aufnahme kaufen")


TAG_NAME_PATTERN = re.compile(r"^[A-Za-z0-9ÄÖÜäöüß_\-]+$")


class AdminTagForm(FlaskForm):
    name = StringField(
        "Name (Kurzbezeichnung / Anker)",
        filters=[strip_whitespace],
        validators=[
            DataRequired(message="Bitte einen Tag-Namen angeben."),
            Length(max=100),
        ],
    )
    description = StringField(
        "Beschreibung",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=300)],
    )
    visible = BooleanField("Für Mitglieder unter „Meine Tags“ sichtbar")
    photopath = StringField(
        "Foto-Verzeichnis",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=300)],
    )
    photographer = StringField(
        "Fotograf",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=200)],
    )
    rescan_photos = BooleanField(
        "Fotos im Verzeichnis jetzt einlesen / aktualisieren"
    )
    ticket_title = StringField(
        "Karten-Titel",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=300)],
    )
    ticket_description = StringField(
        "Karten-Beschreibung",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=500)],
    )
    ticketmap_latexname = StringField(
        "Karten-Saalplan",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=100)],
    )
    recording = StringField(
        "Aufnahme-Verzeichnis (unter cds/flac/ bzw. cds/mp3/)",
        filters=[strip_whitespace],
        validators=[Optional(), Length(max=200)],
    )
    rescan_recording = BooleanField(
        "Aufnahme-Metadaten (Dauer, Bytegröße & SHA-256) jetzt neu einlesen"
    )
    submit = SubmitField("Speichern")

    def validate_name(self, field: StringField) -> None:
        raw = (field.data or "").strip()
        if raw and not TAG_NAME_PATTERN.match(raw):
            raise ValidationError(
                "Tag-Name darf keine Leerzeichen oder Sonderzeichen enthalten."
            )


class AdminTagDeleteForm(FlaskForm):
    submit = SubmitField("Tag endgültig löschen")


class AdminRecordingScanForm(FlaskForm):
    scan_all = HiddenField(validators=[Optional(), AnyOf(["", "0", "1"])])
    submit = SubmitField("Aufnahmen-Scan starten")


class AdminPhotoScanForm(FlaskForm):
    submit = SubmitField("Fotos einlesen")
