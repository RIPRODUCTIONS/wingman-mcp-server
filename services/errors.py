"""What a caller is told when a paid call fails.

An exception's own text is for the log: it can hold internal addresses, or whatever an upstream
service answered. The caller only ever gets a fixed sentence from MESSAGES, picked by `code`, or
the `public` one of a Refused, for a sentence that has to name this server's own settings.
"""


class Refused(ValueError):
    """The caller can fix this by changing the request (400)."""

    def __init__(self, code: str, detail: str, public: str = ""):
        super().__init__(detail)
        self.code = code
        self.public = public


class Unavailable(RuntimeError):
    """Something this server depends on did not deliver (503)."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


MESSAGES = {
    # 400
    "bad_url": "This is not a URL that can be fetched. Send a full http:// or https:// URL.",
    "private_address": "Refusing to fetch a URL that resolves to a non-public address.",
    "page_too_large": "The page is larger than 5 MB, the most this service reads.",
    "page_too_complex": "The page takes more time or memory to read than this service allows, usually because it has very many or deeply nested elements.",
    "bad_fields": (
        "Unknown name in extract_fields. Allowed: title, text, links, meta, headings, tables, images, "
        "og_tags, structured_data."
    ),
    "bad_content_type": "Unknown type. Use one of: blog_post, social_caption, script, email, product_description.",
    "bad_length": "Unknown length. Use one of: short, medium, long.",
    # 503
    "site_unreachable": "Could not connect to that site. Check the host name, or try again later.",
    "site_redirects": "That site redirects too many times.",
    "site_timeout": "That site took too long to answer. Try again later.",
    "site_failed": "That site broke off the connection or sent an answer that cannot be read. Try again later.",
    "llm_down": "The language model service is not reachable right now. Try again later.",
    "llm_refused": (
        "The language model service did not accept this request. If you sent `model` or `messages`, check them; "
        "otherwise try again later."
    ),
    "llm_failed": "The language model service failed to answer. Try again later.",
    "image_down": "The image service is not reachable right now. Try again later.",
    "image_failed": "The image service could not make this image. Try again later.",
    "image_timeout": "The image took longer than 120 seconds and was given up. Try again later.",
}

DEFAULTS = {
    400: "The request could not be processed. Check the values you sent.",
    503: "The service could not finish this call. Try again later.",
    500: "Internal error",
}


def public_message(exc: Exception, status: int) -> str:
    return getattr(exc, "public", "") or MESSAGES.get(getattr(exc, "code", "")) or DEFAULTS[status]
