import pytest
from affine_terminal.config import Profile
from affine_terminal.models import AffineError
from affine_terminal.transport import MCPTransport
from affine_terminal.cli import clean

@pytest.mark.parametrize("url", ["http://example.org", "https://a:b@example.org", "https://example.org/?token=x", "https://example.org/#x"])
def test_reject_unsafe_url(url):
    with pytest.raises(AffineError):
        Profile(url).validate()

@pytest.mark.parametrize("name,write", [("delete_doc",False),("read_doc",True),("unknown",False)])
async def test_no_write_even_if_caller_mislabels_action(name,write):
    with pytest.raises(AffineError, match="blocked"):
        await MCPTransport(None, Profile("https://example.org")).call(name, {}, write=write)


def test_strip_terminal_escape():
    assert clean("a\x1bb\x07") == "ab"
