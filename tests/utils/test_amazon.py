"""Tests for Amazon utility functions."""

import email
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from yarl import URL

from custom_components.mail_and_packages.const import (
    AMAZON_DELIVERED_SUBJECT,
    AMAZON_DELIVERING_SUBJECT,
    AMAZON_DOMAINS,
    AMAZON_ORDERED_SUBJECT,
    AMAZON_SHIPMENT_SUBJECT,
)
from custom_components.mail_and_packages.utils.amazon import (
    _extract_hub_code,
    amazon_date_regex,
    amazon_date_search,
    amazon_email_addresses,
    download_amazon_img,
    extract_amazon_order_details,
    extract_order_numbers,
    filter_amazon_strings,
    get_amazon_image_urls,
    get_decoded_subject,
    get_email_body,
    get_html_body,
    search_amazon_emails,
)
from custom_components.mail_and_packages.utils.amazon_image import (
    extract_amazon_image_urls,
)
from custom_components.mail_and_packages.utils.cache import EmailCache

_AMAZON_PHOTO_URL = "https://us-prod-temp.s3.amazonaws.com/test.jpg"


def test_get_decoded_subject_error_handling():
    """Test get_decoded_subject with invalid encoding."""
    msg = email.message_from_string("Subject: =?UTF-8?Q?Test?=")
    # Mock decode_header to return a bad encoding
    with patch(
        "custom_components.mail_and_packages.utils.amazon.decode_header",
        return_value=[(b"Test", "invalid-encoding")],
    ):
        result = get_decoded_subject(msg)
        assert result == "Test"


def test_get_decoded_subject_no_subject():
    """Test get_decoded_subject with no subject."""
    msg = email.message_from_string("From: test@test.com")
    assert get_decoded_subject(msg) == ""


def test_get_email_body_error_handling():
    """Test get_email_body with decoding error."""
    msg = MagicMock()
    msg.is_multipart.side_effect = ValueError("Mocked error")
    assert get_email_body(msg) == ""


def test_extract_order_numbers_str_pattern():
    """Test extract_order_numbers with string pattern."""
    result = extract_order_numbers("Order 123-4567890-1234567", r"\d{3}-\d{7}-\d{7}")
    assert result == ["123-4567890-1234567"]


def test_amazon_email_addresses_str_input():
    """Test amazon_email_addresses with string input for fwds."""
    # When fwds is a string, it's treated as a single forwarder.
    # If the forwarder matches AMAZON_DOMAINS, it gets prefixes added.
    result = amazon_email_addresses(fwds="amazon.com")
    assert "order-update@amazon.com" in result

    # If it doesn't match and has no @, it should be discarded.
    result = amazon_email_addresses(fwds="forward.com")
    assert "order-update@forward.com" not in result


def test_amazon_email_addresses_comma_separated_domains():
    """Comma-separated amazon_domain values should expand into per-domain addresses."""
    result = amazon_email_addresses(domain="amazon.com,amazon.de")
    assert "order-update@amazon.com" in result
    assert "versandbestaetigung@amazon.de" in result
    assert not any("," in address for address in result)


def test_amazon_date_regex_ankunft():
    """German Ankunft arrival wording should be parsed."""
    assert amazon_date_regex("Ankunft heute") == "heute"


@pytest.mark.asyncio
async def test_search_amazon_emails_invalid_days():
    """Test search_amazon_emails with invalid days input."""
    mock_acc = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.utils.amazon.email_search",
        new_callable=AsyncMock,
    ) as mock_search:
        mock_search.return_value = ("OK", [None])
        await search_amazon_emails(
            mock_acc, ["test@amazon.com"], "invalid", domain="amazon.com"
        )
        # Should default to DEFAULT_AMAZON_DAYS (3)
        assert mock_search.called


def test_extract_hub_code():
    """Test _extract_hub_code logic."""
    # Hub pattern: (Your pickup code is <b>)(\d{6})
    # Subject pattern: (a package to pick up)(.*)(\d{6})
    assert (
        _extract_hub_code(
            "Body",
            "(Your pickup code is <b>)(\\d{6})",
            "a package to pick up 123456",
            "(a package to pick up)(.*)(\\d{6})",
        )
        == "123456"
    )
    assert (
        _extract_hub_code(
            "Your pickup code is <b>456789",
            "(Your pickup code is <b>)(\\d{6})",
            "Subject",
            "None",
        )
        == "456789"
    )
    # Folded RFC 5322 subject header
    assert (
        _extract_hub_code(
            "Body",
            "(Your pickup code is <b>|Pickup code\\s*(?:<[^>]*>\\s*)*)(\\d{6})",
            "You have a package to pick up at the Whole Foods Amazon Locker -\r\n 654321",
            "(a package to pick up)(.*)(\\d{6})",
        )
        == "654321"
    )
    # Updated body format ("Pickup code 123456" and HTML-wrapped)
    assert (
        _extract_hub_code(
            "Pickup code 789012",
            "(Your pickup code is <b>|Pickup code\\s*(?:<[^>]*>\\s*)*)(\\d{6})",
            "Unrelated Subject",
            "(a package to pick up)(.*)(\\d{6})",
        )
        == "789012"
    )
    assert (
        _extract_hub_code(
            "Pickup code <b>345678</b>",
            "(Your pickup code is <b>|Pickup code\\s*(?:<[^>]*>\\s*)*)(\\d{6})",
            "Unrelated Subject",
            "(a package to pick up)(.*)(\\d{6})",
        )
        == "345678"
    )


def test_amazon_date_search_default():
    """Test amazon_date_search with default patterns."""
    # AMAZON_TIME_PATTERN_END contains "Track your"
    assert amazon_date_search("Some text Track your order") != -1


def test_amazon_date_regex_default():
    """Test amazon_date_regex with default patterns."""
    # AMAZON_TIME_PATTERN_REGEX contains "Arriving (\w+ \d+)"
    assert amazon_date_regex("Arriving March 25") == "March 25"
    assert amazon_date_regex("Expected by Fri, Oct 23") == "Fri, Oct 23"
    assert amazon_date_regex("Expected by Oct 23") == "Oct 23"


@pytest.mark.asyncio
async def test_get_amazon_image_urls_basic():
    """Test get_amazon_image_urls basic path."""
    mock_acc = AsyncMock()
    mock_acc.fetch.return_value = (
        "OK",
        [
            b"RFC822",
            b'Content-Type: text/html\n\n<img src="https://us-prod-temp.s3.amazonaws.com/test.jpg">',
        ],
    )
    # AMAZON_IMG_PATTERN and AMAZON_IMG_LIST check
    with patch(
        "custom_components.mail_and_packages.utils.amazon_image.email_fetch",
        new_callable=AsyncMock,
    ) as mock_fetch:
        mock_fetch.return_value = (
            "OK",
            [
                b"RFC822",
                b'Content-Type: text/html\n\n<img src="https://us-prod-temp.s3.amazonaws.com/test.jpg">',
            ],
        )
        result = await get_amazon_image_urls("1", mock_acc)
        assert isinstance(result, list)
        assert "https://us-prod-temp.s3.amazonaws.com/test.jpg" in result


def test_get_decoded_subject_non_bytes_decoded():
    """Test get_decoded_subject where decode_header returns non-bytes (Line 51)."""
    msg = MagicMock()
    msg["subject"] = "Test"
    with patch(
        "custom_components.mail_and_packages.utils.amazon.decode_header",
        return_value=[("String Subject", "utf-8")],
    ):
        assert get_decoded_subject(msg) == "String Subject"


def test_get_decoded_subject_multiple_encoded_parts():
    """Test get_decoded_subject joins multi-part encoded headers."""
    msg = email.message_from_string(
        "Subject: =?UTF-8?Q?Ihre_Sendung?= =?UTF-8?Q?_ist_unterwegs_=F0=9F=9A=9A?="
    )
    assert get_decoded_subject(msg) == "Ihre Sendung ist unterwegs \U0001f69a"


def test_get_decoded_subject_from_html_title():
    """Test get_decoded_subject falls back to HTML title when Subject is missing."""
    msg = email.message_from_string(
        "From: test@test.com\n"
        "Content-Type: text/html; charset=utf-8\n"
        "\n"
        "<html><head><title>Package delivered</title></head>"
        "<body>Your order arrived.</body></html>"
    )
    assert get_decoded_subject(msg) == "Package delivered"


def test_amazon_email_addresses_various_fwds():
    """Test amazon_email_addresses with various fwd types."""
    # Prefixes are not language-filtered so English + localized local-parts
    # (AMAZON_EMAIL + AMAZON_SHIPMENT_TRACKING) are all expanded.
    none_result = amazon_email_addresses(fwds=None)
    assert "order-update@amazon.com" in none_result
    assert "shipment-tracking@amazon.com" in none_result
    assert "versandbestaetigung@amazon.com" in none_result
    # Non-list/tuple fwds are ignored the same as None
    assert amazon_email_addresses(fwds=123) == none_result


@pytest.mark.asyncio
async def test_download_amazon_img_success(hass, tmp_path):
    """Test download_amazon_img success path (Lines 174-185)."""

    img_url = f"{_AMAZON_PHOTO_URL}?X-Amz-Date=20261110T120000Z&amp;X-Amz-Expires=300"
    img_path = str(tmp_path)
    img_name = "test.jpg"

    # Mocking aiohttp session
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.headers = {"content-type": "image/jpeg"}
    mock_resp.read.return_value = b"image data"

    mock_get = MagicMock()
    mock_get.__aenter__.return_value = mock_resp

    with (
        patch("aiohttp.ClientSession.get", return_value=mock_get) as request,
        patch(
            "custom_components.mail_and_packages.utils.amazon_image.io_save_file",
        ) as mock_save,
    ):
        await download_amazon_img(img_url, img_path, img_name, hass)
        request.assert_called_once_with(
            URL(f"{_AMAZON_PHOTO_URL}?X-Amz-Date=20261110T120000Z&X-Amz-Expires=300"),
            allow_redirects=False,
        )
        assert mock_save.called


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/test.jpg",
        "http://us-prod-temp.s3.amazonaws.com/test.jpg",
        "https://us-prod-temp.s3.amazonaws.com:8443/test.jpg",
        "https://us-prod-temp.s3.amazonaws.com:invalid/test.jpg",
    ],
)
async def test_download_amazon_img_rejects_disallowed_urls(hass, tmp_path, url):
    """Reject disallowed destinations before starting an HTTP session."""
    with patch("aiohttp.ClientSession") as session:
        await download_amazon_img(url, str(tmp_path), "test.jpg", hass)
    session.assert_not_called()


@pytest.mark.asyncio
async def test_download_amazon_img_client_error(hass, tmp_path, caplog):
    """Test download_amazon_img with aiohttp error (Line 184)."""

    caplog.set_level("ERROR")
    img_url = _AMAZON_PHOTO_URL
    img_path = str(tmp_path)
    img_name = "test.jpg"

    # Mocking ClientSession.get to raise ClientError when called
    with patch(
        "aiohttp.ClientSession.get",
        side_effect=aiohttp.ClientError("Connection failed"),
    ):
        await download_amazon_img(img_url, img_path, img_name, hass)
        assert "Problem downloading file" in caplog.text


@pytest.mark.asyncio
async def test_search_amazon_emails_with_cache():
    """Test search_amazon_emails with EmailCache (Line 194)."""
    mock_acc = AsyncMock()
    cache = EmailCache(mock_acc)
    # Populate cache with a subject that matches AMAZON_SHIPMENT_SUBJECT "Shipped:"
    cache._cache_headers["1"] = (
        "OK",
        [b"Subject: Shipped: Your Amazon.com order"],
    )

    with patch(
        "custom_components.mail_and_packages.utils.amazon.email_search",
        new_callable=AsyncMock,
    ) as mock_search:
        mock_search.return_value = ("OK", [b"1"])
        result = await search_amazon_emails(
            mock_acc, ["test@amazon.com"], 1, domain="amazon.com", cache=cache
        )
        assert result == [b"1"]


def test_filter_amazon_strings_branches():
    """Test all branches of filter_amazon_strings."""

    # Test with unmapped domain (.co.uk)
    # Should only return base English strings
    test_list = ["order-update@", "versandbestaetigung@"]
    result = filter_amazon_strings(test_list, "amazon.co.uk")
    assert result == ["order-update@"]

    # Test with mapped domain (.de)
    # Should return both English and German strings
    result = filter_amazon_strings(test_list, "amazon.de")
    assert result == ["order-update@", "versandbestaetigung@"]

    # Test with amazon.ca
    # Should return both English and French strings
    test_list = ["order-update@", "confirmation-commande@"]
    result = filter_amazon_strings(test_list, "amazon.ca")
    assert "order-update@" in result
    assert "confirmation-commande@" in result

    # Test with amazon.com
    # Should only return English strings (no Spanish fallback anymore)
    test_list = ["order-update@", "confirmar-envio@"]
    result = filter_amazon_strings(test_list, "amazon.com")
    assert result == ["order-update@"]

    # Test with comma-separated multi-domain string
    test_list = ["Delivered", "Geliefert:", "Livré", "Entregado:"]
    result = filter_amazon_strings(test_list, "amazon.de,amazon.fr")
    assert result == [
        "Delivered",
        "Geliefert:",
        "Livré",
    ]


@pytest.mark.parametrize("domain", [*AMAZON_DOMAINS, "amazon.example"])
@pytest.mark.parametrize(
    ("subjects", "english_subjects"),
    [
        (AMAZON_DELIVERED_SUBJECT, ["Delivered", "Your Amazon order has arrived!"]),
        (AMAZON_DELIVERING_SUBJECT, ["Out for delivery"]),
        (AMAZON_SHIPMENT_SUBJECT, ["Shipped", "Dispatched", "Out for delivery"]),
        (AMAZON_ORDERED_SUBJECT, ["Ordered"]),
    ],
    ids=["delivered", "delivering", "shipment", "ordered"],
)
def test_filter_amazon_strings_retains_english(domain, subjects, english_subjects):
    """Keep English status subjects regardless of the marketplace domain."""
    filtered = filter_amazon_strings(subjects, domain)
    for subject in english_subjects:
        assert subject in filtered


@pytest.mark.parametrize("domain", ["amazon.de", "amazon.ca", "amazon.com"])
def test_filter_amazon_strings_deduplicates_without_mutating_input(domain):
    """Keep stable English/local ordering without duplicates or input mutations."""
    subjects = ["Geliefert:", "Delivered", "Delivered", "Geliefert:", "Entregado:"]
    original = subjects.copy()
    expected = ["Delivered", "Geliefert:"] if domain == "amazon.de" else ["Delivered"]
    assert filter_amazon_strings(subjects, domain) == expected
    assert subjects == original
    assert filter_amazon_strings([], domain) == []


@pytest.mark.asyncio
async def test_get_amazon_image_urls_with_cache():
    """Test get_amazon_image_urls with EmailCache (Line 243)."""
    mock_acc = AsyncMock()
    cache = EmailCache(mock_acc)
    # Populate cache with a domain in AMAZON_IMG_LIST
    cache._cache_rfc822["1"] = (
        "OK",
        [
            b"RFC822",
            b'Content-Type: text/html\n\n<img src="https://us-prod-temp.s3.amazonaws.com/test.jpg">',
        ],
    )

    result = await get_amazon_image_urls("1", mock_acc, cache=cache)
    assert "https://us-prod-temp.s3.amazonaws.com/test.jpg" in result


def test_amazon_email_addresses_forwarder_variations():
    """Test amazon_email_addresses with full emails, standard domains, and invalid domains."""
    # Case 1: Full email address from personal domain
    # Should be preserved as-is.
    fwds = ["my-forwarder@gmail.com"]
    result = amazon_email_addresses(fwds=fwds)
    assert "my-forwarder@gmail.com" in result
    assert "order-update@my-forwarder@gmail.com" not in result

    # Case 2: Standard Amazon domain (no @)
    # Should have prefixes prepended.
    fwds = ["amazon.com"]
    result = amazon_email_addresses(fwds=fwds)
    assert "order-update@amazon.com" in result
    assert "amazon.com" not in result

    # Case 3: Non-Amazon domain without @
    # Should be discarded (not in AMAZON_DOMAINS).
    fwds = ["example.com"]
    result = amazon_email_addresses(fwds=fwds)
    assert "order-update@example.com" not in result
    assert "example.com" not in result


def test_get_email_body_multipart_no_text_plain_non_message_payload():
    """Test get_email_body with a multipart message that lacks a text/plain part."""
    msg = MagicMock(spec=email.message.Message)

    msg.is_multipart.return_value = True

    # Mock walk() to return nothing that matches text/plain
    part = MagicMock(spec=email.message.Message)
    part.get_content_type.return_value = "text/html"
    msg.walk.return_value = [msg, part]

    # Mock get_payload(0) to return a string instead of a Message object
    msg.get_payload.side_effect = lambda i=None, decode=False: (
        "string payload" if i == 0 else ["part1"]
    )

    # This should trigger line 75: return str(payload)
    result = get_email_body(msg)
    assert result == "string payload"


def test_get_email_body_attribute_error():
    """Test get_email_body handles AttributeError during payload decoding."""
    msg = MagicMock(spec=email.message.Message)

    msg.is_multipart.return_value = False
    # Triggers AttributeError on get_payload(decode=True).decode(...)
    msg.get_payload.return_value = None

    assert get_email_body(msg) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 404])
async def test_download_amazon_img_non_200_status(hass, tmp_path, status):
    """Skip responses that do not contain a successful image download."""
    img_url = _AMAZON_PHOTO_URL
    img_path = str(tmp_path)
    img_name = "test.jpg"

    mock_resp = AsyncMock()
    mock_resp.status = status
    mock_get = MagicMock()
    mock_get.__aenter__.return_value = mock_resp
    mock_get.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("aiohttp.ClientSession.get", return_value=mock_get),
        patch(
            "custom_components.mail_and_packages.utils.amazon_image.io_save_file",
        ) as mock_save,
    ):
        await download_amazon_img(img_url, img_path, img_name, hass)
        mock_save.assert_not_called()


@pytest.mark.asyncio
async def test_download_amazon_img_non_image_content_type(hass, tmp_path):
    """Test download_amazon_img returns early when content-type is not image (line 223)."""
    img_url = _AMAZON_PHOTO_URL
    img_path = str(tmp_path)
    img_name = "test.jpg"

    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.headers = {"content-type": "text/html"}
    mock_get = MagicMock()
    mock_get.__aenter__.return_value = mock_resp
    mock_get.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("aiohttp.ClientSession.get", return_value=mock_get),
        patch(
            "custom_components.mail_and_packages.utils.amazon_image.io_save_file",
        ) as mock_save,
    ):
        await download_amazon_img(img_url, img_path, img_name, hass)
        mock_save.assert_not_called()


@pytest.mark.asyncio
async def test_download_amazon_img_content_length_too_large(hass, tmp_path, caplog):
    """Test download_amazon_img returns early when content-length exceeds limit (lines 226-230)."""
    img_url = _AMAZON_PHOTO_URL
    img_path = str(tmp_path)
    img_name = "test.jpg"

    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.headers = {
        "content-type": "image/jpeg",
        "content-length": str(11 * 1024 * 1024),  # 11 MB > 10 MB limit
    }
    mock_get = MagicMock()
    mock_get.__aenter__.return_value = mock_resp
    mock_get.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("aiohttp.ClientSession.get", return_value=mock_get),
        patch(
            "custom_components.mail_and_packages.utils.amazon_image.io_save_file",
        ) as mock_save,
    ):
        await download_amazon_img(img_url, img_path, img_name, hass)
        mock_save.assert_not_called()

    assert "Amazon image too large to download" in caplog.text


@pytest.mark.asyncio
async def test_download_amazon_img_body_exceeds_size_limit(hass, tmp_path, caplog):
    """Test download_amazon_img returns early when downloaded data exceeds limit (lines 54-57)."""
    img_url = _AMAZON_PHOTO_URL
    img_path = str(tmp_path)
    img_name = "test.jpg"

    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.headers = {
        "content-type": "image/jpeg",
        "content-length": "0",  # Header was missing or within limit
    }
    # Body data exceeds 10 MB limit
    mock_resp.read.return_value = b"x" * (10 * 1024 * 1024 + 1)
    mock_get = MagicMock()
    mock_get.__aenter__.return_value = mock_resp
    mock_get.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("aiohttp.ClientSession.get", return_value=mock_get),
        patch(
            "custom_components.mail_and_packages.utils.amazon_image.io_save_file",
        ) as mock_save,
    ):
        await download_amazon_img(img_url, img_path, img_name, hass)
        mock_save.assert_not_called()

    assert "Amazon image exceeds size limit after download, discarding" in caplog.text


def test_amazon_email_addresses_with_fwds_list():
    """Test amazon_email_addresses with list containing full email and domain substring."""
    result = amazon_email_addresses(fwds=["forwarder@example.com", "amazon.de"])
    assert "forwarder@example.com" in result
    assert "versandbestaetigung@amazon.de" in result


@pytest.mark.asyncio
async def test_search_amazon_emails_single_and_multi_domain():
    """Test search_amazon_emails with single domain and multi-domain."""
    mock_account = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.utils.amazon.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b"1 2"]),
    ) as mock_search:
        res_single = await search_amazon_emails(
            account=mock_account,
            address_list=["order-update@amazon.de"],
            days=3,
            domain="amazon.de",
        )
        assert res_single == [b"1", b"2"]
        single_subjects = mock_search.call_args.kwargs["subject"]
        assert "Delivered" in single_subjects
        assert "Geliefert:" in single_subjects
        assert "Livré" not in single_subjects

        res_multi = await search_amazon_emails(
            account=mock_account,
            address_list=["order-update@amazon.com"],
            days=3,
            domain="amazon.com,amazon.de",
        )
        assert res_multi == [b"1", b"2"]
        assert mock_search.call_count == 2
        multi_subjects = mock_search.call_args.kwargs["subject"]
        assert "Delivered" in multi_subjects
        assert "Geliefert:" in multi_subjects
        assert "Livré" not in multi_subjects
        assert len(multi_subjects) == len(set(multi_subjects))


def test_amazon_email_addresses_fr():
    """Test amazon_email_addresses for amazon.fr includes all required French senders."""
    addresses = amazon_email_addresses(domain="amazon.fr")
    assert addresses == [
        "confirmation-commande@amazon.fr",
        "order-update@amazon.fr",
        "shipment-tracking@amazon.fr",
        "auto-confirm@amazon.fr",
        "pickup-point@amazon.fr",
    ]


def test_amazon_email_addresses_it():
    """Test amazon_email_addresses for amazon.it includes Italian senders."""
    addresses = amazon_email_addresses(domain="amazon.it")
    assert addresses == [
        "conferma-spedizione@amazon.it",
        "order-update@amazon.it",
        "shipment-tracking@amazon.it",
        "auto-confirm@amazon.it",
        "pickup-point@amazon.it",
    ]


def test_amazon_email_addresses_es():
    """Test amazon_email_addresses for amazon.es includes Spanish senders."""
    addresses = amazon_email_addresses(domain="amazon.es")
    assert addresses == [
        "confirmar-envio@amazon.es",
        "order-update@amazon.es",
        "shipment-tracking@amazon.es",
        "auto-confirm@amazon.es",
        "pickup-point@amazon.es",
    ]


def test_amazon_email_addresses_nl():
    """Test amazon_email_addresses for amazon.nl includes Dutch senders."""
    addresses = amazon_email_addresses(domain="amazon.nl")
    assert addresses == [
        "update-bestelling@amazon.nl",
        "verzending-volgen@amazon.nl",
        "auto-bevestiging@amazon.nl",
        "order-update@amazon.nl",
        "shipment-tracking@amazon.nl",
        "auto-confirm@amazon.nl",
        "pickup-point@amazon.nl",
    ]


def test_amazon_email_addresses_com_be():
    """Test amazon_email_addresses for amazon.com.be includes Belgian senders."""
    addresses = amazon_email_addresses(domain="amazon.com.be")
    assert addresses == [
        "update-bestelling@amazon.com.be",
        "verzending-volgen@amazon.com.be",
        "auto-bevestiging@amazon.com.be",
        "confirmation-commande@amazon.com.be",
        "order-update@amazon.com.be",
        "shipment-tracking@amazon.com.be",
        "auto-confirm@amazon.com.be",
        "pickup-point@amazon.com.be",
    ]


def test_amazon_email_addresses_fwds():
    """Test amazon_email_addresses with user forwarder addresses."""
    addresses = amazon_email_addresses(
        fwds=["custom-forwarder@example.com", "amazon.de"], domain="amazon.fr"
    )
    assert "custom-forwarder@example.com" in addresses
    assert "versandbestaetigung@amazon.de" in addresses
    assert "confirmation-commande@amazon.fr" in addresses


def test_filter_amazon_strings_fr():
    """Test filter_amazon_strings for amazon.fr retains French subject strings."""
    subjects = [
        "Expédié",
        "En cours de livraison",
        "Livré",
        "Livrés",
        "Livraison",
        "Commandé",
        "Shipped:",
    ]
    filtered = filter_amazon_strings(subjects, "amazon.fr")
    assert "Expédié" in filtered
    assert "En cours de livraison" in filtered
    assert "Livré" in filtered
    assert "Livrés" in filtered
    assert "Livraison" in filtered
    assert "Commandé" in filtered
    assert "Shipped:" in filtered


def test_amazon_date_regex_fr():
    """Test amazon_date_regex for French date formats."""
    assert amazon_date_regex("Arrivée : aujourd'hui") == "aujourd'hui"
    assert amazon_date_regex("Arrivée : 14 août") == "14 août"
    assert amazon_date_regex("Livraison : aujourd'hui") == "aujourd'hui"
    assert amazon_date_regex("Livraison : 15 août") == "15 août"
    assert amazon_date_regex("Livraison prévue demain") == "demain"
    assert amazon_date_regex("Livraison prévue : 17 août") == "17 août"
    assert amazon_date_regex("Arrivée prévue demain") == "demain"
    assert amazon_date_regex("Arrivée prévue aujourd'hui") == "aujourd'hui"


def test_filter_amazon_strings_es_supports_current_subjects():
    """Amazon España keeps current shipped and ordered subject prefixes."""
    shipment_subjects = filter_amazon_strings(
        AMAZON_SHIPMENT_SUBJECT,
        "amazon.es",
    )
    ordered_subjects = filter_amazon_strings(
        AMAZON_ORDERED_SUBJECT,
        "amazon.es",
    )

    assert "Envío realizado:" in shipment_subjects
    assert "Pedido:" in ordered_subjects


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Tu envío llega hoy antes de las 22:00", "hoy"),
        ("Tu envío llega mañana antes de las 22:00", "mañana"),
    ],
)
def test_amazon_date_regex_es(message, expected):
    """Amazon España relative arrival wording returns the relative day."""
    assert amazon_date_regex(message) == expected


def test_extract_amazon_image_urls_edge_cases():
    """Ignore non-HTML and empty HTML email parts."""
    # Plain text message (no html part)
    msg_plain = email.message_from_string("Content-Type: text/plain\n\nHello")
    assert extract_amazon_image_urls(msg_plain) == []

    # Non-bytes payload
    msg_bad_payload = MagicMock()
    part = MagicMock()
    part.get_content_type.return_value = "text/html"
    part.get_payload.return_value = None  # not bytes or bytearray
    msg_bad_payload.walk.return_value = [part]
    assert extract_amazon_image_urls(msg_bad_payload) == []


def test_get_html_body_decode_failure(caplog):
    """A part that cannot be decoded is logged and yields an empty body."""
    part = MagicMock()
    part.get_content_type.return_value = "text/html"
    part.get_payload.side_effect = ValueError("bad payload")
    msg = MagicMock()
    msg.walk.return_value = [part]

    assert get_html_body(msg) == ""
    assert "Problem decoding html body" in caplog.text


def test_extract_amazon_order_details():
    """Item names and product image are extracted from a shipping email."""
    raw = Path("tests/test_emails/amazon_shipped_details.eml").read_bytes()
    msg = email.message_from_bytes(raw)
    body = get_email_body(msg)
    subject = "Shipped: “OLSA Giant Tumble Tower,...”"

    details = extract_amazon_order_details(subject, body, msg)
    assert details is not None
    assert details["name"].startswith("OLSA Giant Tumble Tower, Toppling Timber")
    assert details["image"].startswith("https://m.media-amazon.com/images/I/")

    # Subject fallback when the body has no item lines
    fallback = extract_amazon_order_details(subject, "", None)
    assert fallback == {"name": "OLSA Giant Tumble Tower,..."}

    # Nothing extractable
    assert extract_amazon_order_details("Delivery update", "", None) is None


def test_amazon_subject_matching_itemized():
    """Test that AMAZON_SHIPMENT_SUBJECT and AMAZON_ORDERED_SUBJECT match itemized subjects."""
    shipped_subject = "Shipped 2 items: Photography Equipment, Household Supplies"
    dispatched_subject = "Dispatched: 'Item Name' and 2 more items"
    ordered_subject = "Ordered 1 item: Pantry Staples"

    assert any(s.lower() in shipped_subject.lower() for s in AMAZON_SHIPMENT_SUBJECT)
    assert any(s.lower() in dispatched_subject.lower() for s in AMAZON_SHIPMENT_SUBJECT)
    assert any(s.lower() in ordered_subject.lower() for s in AMAZON_ORDERED_SUBJECT)


def test_extract_amazon_order_details_single_quotes():
    """Test extracting order details with straight or curved single quotes."""
    fallback = extract_amazon_order_details(
        "Dispatched: 'Wireless Mouse' and 2 more items", "", None
    )
    assert fallback == {"name": "Wireless Mouse"}

    fallback_curved = extract_amazon_order_details(
        "Dispatched: ‘Wireless Mouse’ and 2 more items", "", None
    )
    assert fallback_curved == {"name": "Wireless Mouse"}


@pytest.mark.parametrize("charset", ["utf-8", "iso-8859-1", "windows-1252"])
def test_email_body_uses_the_charset_of_the_part(charset):
    """Accented letters survive in emails that are not UTF-8."""
    text = "Llega mañana"
    html = f"<p>{text}</p>"

    plain = MIMEText(text, "plain", charset)
    assert get_email_body(plain) == text

    multipart = MIMEMultipart("alternative")
    multipart.attach(plain)
    multipart.attach(MIMEText(html, "html", charset))
    assert get_email_body(multipart) == text
    assert get_html_body(multipart) == html


def test_email_body_with_unknown_charset():
    """An unknown charset falls back to UTF-8."""
    msg = email.message_from_bytes(
        b"Content-Type: text/plain; charset=unknown-8bit-x\n\nArriving today",
    )
    assert get_email_body(msg) == "Arriving today"


def test_amazon_domains_includes_mexico():
    """amazon.com.mx is offered as a marketplace."""
    assert "amazon.com.mx" in AMAZON_DOMAINS


def test_amazon_email_addresses_com_mx():
    """amazon.com.mx searches the senders Amazon México actually uses."""
    addresses = amazon_email_addresses(domain="amazon.com.mx")
    assert addresses == [
        "order-update@amazon.com.mx",
        "shipment-tracking@amazon.com.mx",
        "auto-confirm@amazon.com.mx",
        "pickup-point@amazon.com.mx",
    ]


def test_filter_amazon_strings_com_mx_keeps_spanish_subjects():
    """Amazon México searches its Spanish subjects, not only the English ones."""
    subjects = (
        AMAZON_DELIVERED_SUBJECT + AMAZON_SHIPMENT_SUBJECT + AMAZON_ORDERED_SUBJECT
    )
    filtered = filter_amazon_strings(subjects, "amazon.com.mx")

    assert "Entregado:" in filtered
    assert "Enviado:" in filtered
    assert "En proceso de entrega:" in filtered
    assert "Pedido:" in filtered


def test_amazon_com_mx_out_for_delivery_subject():
    """Amazon México's out-for-delivery subject counts as delivering."""
    subject = "En proceso de entrega: «Estuche de almacenamiento...»"
    assert any(s.lower() in subject.lower() for s in AMAZON_DELIVERING_SUBJECT)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Entregado\n\nLlega el martes\n\nJuan - CIUDAD, MEXICO", "martes"),
        ("Entregado\n\nLlega el 9 de diciembre\n\nJuan", "9 de diciembre"),
    ],
)
def test_amazon_date_regex_com_mx(message, expected):
    """Amazon México's weekday and day-month arrival wording is extracted."""
    assert amazon_date_regex(message) == expected
