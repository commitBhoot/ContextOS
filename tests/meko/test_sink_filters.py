from contextos.meko.sink import DEFAULT_KINDS, scrub


def test_scrub_hides_home_directories_and_emails():
    for text in (r"C:\Users\alice\proj\a.py", r"C:\\Users\\alice\\proj", "c:/Users/alice/proj",
                 "/home/alice/proj", "/Users/alice/proj", "mail alice@example.com now"):
        assert "alice" not in scrub(text), text


def test_scrub_keeps_ordinary_text():
    text = "We decided to keep src/contextos/core and the /api/users route."
    assert scrub(text) == text


def test_implementation_dumps_are_not_sent_by_default():
    assert "implementation" not in DEFAULT_KINDS
