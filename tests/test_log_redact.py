"""urllib3 retry logs must not keep api-key query values."""
import logging

from core.log_redact import install, redact_text


def test_redact_text_covers_the_query_names():
    raw = "https://mainnet.helius-rpc.com/?api-key=supersecret&limit=5"
    cleaned = redact_text(raw)
    assert "supersecret" not in cleaned
    assert "api-key=REDACTED" in cleaned
    assert "limit=5" in cleaned
    assert "token=REDACTED" in redact_text("https://x.test/v1?token=abc123")
    assert "apikey=REDACTED" in redact_text("https://x.test/?apikey=zzzz&ok=1")
    assert "access_token=REDACTED" in redact_text("https://x.test/?access_token=keep-me-out")


def test_filter_redacts_every_logger_including_urllib3(caplog):
    install()
    log = logging.getLogger("urllib3.connectionpool.test_redact")
    url = "https://mainnet.helius-rpc.com/?api-key=supersecret&limit=1"
    with caplog.at_level(logging.WARNING, logger="urllib3.connectionpool.test_redact"):
        log.warning("Retrying (%s) after connection broken by %r: %s", "Retry(total=2)", "ReadTimeout", url)
        log.warning("https://rpc.example/?token=abc123")
        log.warning("plain %s", "https://rpc.example/?APIKEY=zzzz")
    text = caplog.text
    assert "supersecret" not in text
    assert "abc123" not in text
    assert "zzzz" not in text
    assert "api-key=REDACTED" in text
    assert "token=REDACTED" in text
    assert "APIKEY=REDACTED" in text or "apikey=REDACTED" in text.lower()
