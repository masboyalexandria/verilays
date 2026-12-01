from dataclasses import dataclass

# Environment variable → Settings field. Every one is needed before a call is placed.
REQUIRED = {
    "VERILAYS_DSN": "dsn",
    "LIVEKIT_URL": "livekit_url",
    "LIVEKIT_API_KEY": "livekit_api_key",
    "LIVEKIT_API_SECRET": "livekit_api_secret",
    "VERILAYS_TESTER_SIP_TRUNK": "sip_trunk",
    "VERILAYS_TESTER_EMAIL": "email",
    "VERILAYS_GOOGLE_CALENDAR": "calendar",
    "GOOGLE_APPLICATION_CREDENTIALS": "google_credentials",
}


@dataclass(frozen=True)
class Settings:
    dsn: str
    livekit_url: str
    livekit_api_key: str
    livekit_api_secret: str
    sip_trunk: str
    email: str
    calendar: str
    google_credentials: str
    caller_id: str | None = None


class SettingsError(Exception):
    pass


class MissingSettings(SettingsError):
    pass


def load(env) -> Settings:
    missing = [name for name in REQUIRED if not env.get(name)]
    if missing:
        raise MissingSettings(f"set {', '.join(missing)} before running the tester")
    values = {field: env[name] for name, field in REQUIRED.items()}
    # Google Calendar doesn't add an invite sent to name+tag@, so a real booking would look missing.
    if "+" in values["email"].partition("@")[0]:
        raise SettingsError("VERILAYS_TESTER_EMAIL must be the mailbox's own address, without a +: "
                            "Google Calendar doesn't add invites sent to a + address")
    return Settings(**values, caller_id=env.get("VERILAYS_TESTER_CALLER_ID") or None)
