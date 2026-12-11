"""Initialize deployment secrets before importing application services."""

from __future__ import annotations

from typing import Any


def initialize_configuration() -> None:
    """Load Streamlit secrets into core configuration at the application edge."""
    import streamlit as st
    from streamlit.errors import StreamlitSecretNotFoundError

    from core.config import configure_secret_values, reload_settings

    secrets: Any = {}
    try:
        if st.runtime.exists():
            secrets_source = st.secrets
            if hasattr(secrets_source, "to_dict"):
                secrets = secrets_source.to_dict()
            else:
                secrets = dict(secrets_source)
    except (StreamlitSecretNotFoundError, RuntimeError):
        pass

    configure_secret_values(secrets)
    reload_settings()
