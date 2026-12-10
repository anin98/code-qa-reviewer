from minishop.text import slugify


def test_slugify_simple():
    assert slugify("Hello World") == "hello-world"
    assert slugify("Hello, World!") == "hello-world"
