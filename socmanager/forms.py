import re

from flask_wtf import FlaskForm
from wtforms import (
    DateField,
    HiddenField,
    IntegerField,
    PasswordField,
    SelectField,
    StringField,
    SubmitField,
)
from wtforms.validators import (
    AnyOf,
    DataRequired,
    Length,
    NumberRange,
    Optional,
    ValidationError,
)

EMAIL_PATTERN = re.compile(
    r'^[a-zA-Z0-9!#$%&\\"*=?^\'()|~_\-.+/]+@([a-zA-Z0-9\-]+\.)+[a-zA-Z]{2,8}$'
)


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
        choices=[("female", "Frau"), ("male", "Herr")],
        validators=[DataRequired(message="Notwendige Angabe.")],
    )
    name = StringField(
        "Nachname",
        validators=[DataRequired(message="Notwendige Angabe."), Length(max=200)],
    )
    email = StringField(
        "E-Mail",
        validators=[
            DataRequired(message="Notwendige Angabe."),
            Length(max=320),
            validate_email_list,
        ],
    )
    submit = SubmitField("Rundschreiben abonnieren")


class NewsletterUnsubscribeForm(FlaskForm):
    remove = HiddenField(validators=[DataRequired(), Length(max=320)])
    submit = SubmitField("Abbestellen")


class LoginForm(FlaskForm):
    login = StringField(
        "Benutzername",
        validators=[DataRequired(message="Notwendige Angabe."), Length(max=200)],
    )
    passwd = PasswordField(
        "Passwort",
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
