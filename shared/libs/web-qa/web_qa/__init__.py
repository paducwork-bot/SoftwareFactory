"""SoftwareFactory Black-Box Chrome Web QA Flow (100% URL-first, zero project-code access)."""

from .account_vault import (
    AccountVault,
    BlackBoxBoundaryError,
    ensure_non_project_path,
    generate_synthetic_account,
    get_sf_root,
    redact_secrets_in_obj,
    redact_text,
    sanitize_url_for_log,
    validate_target_url,
)
from .blackbox_engine import BlackBoxWebQAFlow, FlowConfig
from .cdp_driver import AuxCDPTab, ChromeTabDriver, TelemetryRecorder, resolve_default_qa_profile
from .dom_inspector import INSPECT_PAGE_JS
from .google_oauth import (
    INSPECT_CHROME_GMAIL_SESSION_JS,
    INSPECT_GOOGLE_AUTH_JS,
    execute_google_oauth_login,
    inspect_chrome_profile_gmail_session,
    interactive_setup_chrome_gmail_session,
)
from .mail_verifier import (
    CHROME_GMAIL_CLICK_FIRST_ROW_JS,
    CHROME_GMAIL_READ_OPEN_MESSAGE_JS,
    CHROME_GMAIL_SEARCH_EXTRACT_JS,
    GmailVerificationFetcher,
    VerificationArtifact,
    detect_gmail_cli_account,
    extract_verification_from_email,
    load_mail_config,
    save_mail_config,
)
from .onboarding_handler import (
    INSPECT_ONBOARDING_JS,
    INSPECT_OPEN_LISTBOX_OPTIONS_JS,
    complete_onboarding_flow,
)

__all__ = [
    "AccountVault",
    "AuxCDPTab",
    "BlackBoxBoundaryError",
    "BlackBoxWebQAFlow",
    "CHROME_GMAIL_CLICK_FIRST_ROW_JS",
    "CHROME_GMAIL_READ_OPEN_MESSAGE_JS",
    "CHROME_GMAIL_SEARCH_EXTRACT_JS",
    "ChromeTabDriver",
    "FlowConfig",
    "GmailVerificationFetcher",
    "INSPECT_CHROME_GMAIL_SESSION_JS",
    "INSPECT_GOOGLE_AUTH_JS",
    "INSPECT_ONBOARDING_JS",
    "INSPECT_OPEN_LISTBOX_OPTIONS_JS",
    "INSPECT_PAGE_JS",
    "TelemetryRecorder",
    "VerificationArtifact",
    "complete_onboarding_flow",
    "detect_gmail_cli_account",
    "ensure_non_project_path",
    "execute_google_oauth_login",
    "extract_verification_from_email",
    "generate_synthetic_account",
    "get_sf_root",
    "inspect_chrome_profile_gmail_session",
    "interactive_setup_chrome_gmail_session",
    "load_mail_config",
    "redact_secrets_in_obj",
    "redact_text",
    "resolve_default_qa_profile",
    "sanitize_url_for_log",
    "save_mail_config",
    "validate_target_url",
]
