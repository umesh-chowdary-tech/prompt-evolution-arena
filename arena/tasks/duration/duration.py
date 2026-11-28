def parse_duration(text):
    """Parse a duration like '1h30m' or '45s' and return total seconds."""
    if text.endswith("h"):
        return int(text[:-1]) * 3600
    if text.endswith("m"):
        return int(text[:-1]) * 60
    return int(text[:-1])
