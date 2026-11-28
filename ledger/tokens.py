"""Approximate the gateway's input token count."""


def estimate_tokens(text: str) -> int:
    non_ascii = sum(ord(character) > 127 for character in text)
    ascii_count = len(text) - non_ascii
    return (ascii_count + 3) // 4 + non_ascii
