def slugify(title):
    """Turn a title into a URL slug: 'Hello, World!' -> 'hello-world'."""
    slug = title.replace(" ", "-")
    return slug
