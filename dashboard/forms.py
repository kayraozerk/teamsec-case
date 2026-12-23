"""The two forms of the dashboard, with Turkish error messages."""

from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError

MIB = 1024 * 1024


class LoginForm(AuthenticationForm):
    # NEDEN one message for every failure: it must not tell which user names exist.
    error_messages = {
        "invalid_login": "Kullanıcı adı veya parola hatalı.",
        "inactive": "Kullanıcı adı veya parola hatalı.",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].label = "Kullanıcı adı"
        self.fields["password"].label = "Parola"
        for field in self.fields.values():
            field.error_messages["required"] = "Bu alanı doldurun."


def _check_size(upload) -> None:
    limit = settings.MAX_UPLOAD_FILE_BYTES
    if upload.size > limit:
        raise ValidationError(f"Dosya çok büyük. En fazla {limit // MIB} MiB olabilir.")


def _csv_field(label: str, help_text: str) -> forms.FileField:
    return forms.FileField(
        label=label,
        help_text=help_text,
        validators=[_check_size],
        widget=forms.FileInput(attrs={"accept": ".csv,text/csv"}),
        error_messages={
            "required": "Bir CSV dosyası seçin.",
            "empty": "Seçilen dosya boş. Dolu bir CSV dosyası seçin.",
        },
    )


class UploadForm(forms.Form):
    # NEDEN no tenant or loan type field: they come from the login and the page address.
    credit = _csv_field("Kredi dosyası", "Her satırı bir kredi olan CSV")
    payment = _csv_field("Ödeme planı dosyası", "Her satırı bir taksit olan CSV")
