import unittest
from urllib.parse import parse_qs, quote

from tests.test_portal import LOGIN_HTML, make_client


# Fixed answers from the school's encryptedPassword() and RSAUtils, run with
# synthetic inputs and this test key. Tests never need the portal or a JS engine.
EXPONENT = "10001"
MODULUS = "ca1f532b74d29b9dbb1590476dc87c99"
PASSWORD = "Demo!7xy"
MAC = "02-12-34-56-78-9a"
WITH_MAC = "564ec83e84591e603630800297d84fdd 335d5e03e3ad4b9c12d1be605fb83a55"
MISSING_MAC = "092f9964ba6cdde3f44d83d124938f56 3c3409b4f99688a19190365b4f94b5b6"
ESCAPED_MAC = (
    "c2cfd7fd1a459c036b3afa9f50707c6d 1e941f72a399cb6fa46c57f6c30a7267 "
    "9bf71881afc7561277d6cc688b2ff958"
)
MULTI_BLOCK = (
    "7adcd8e4f0d476bdf8a5d72ed6284328 7d1d396dcc60e274221ae7602517bc3a "
    "6b27deb0c86f2514fefd428dfc1414a0 12d9b81fe3b088d8b4e124dbe2c11271 "
    "07c30b66dd11f66eb153d5aa5049eb81"
)


class PasswordFormTests(unittest.TestCase):
    def fields(self, password=PASSWORD, query="", **config):
        client = make_client(password=password, **{"password_encrypt": "auto", **config})
        client._fetch_page_info = lambda *args: {
            "passwordEncrypt": "true", "publicKeyExponent": EXPONENT, "publicKeyModulus": MODULUS,
        }
        url = client.portal_base + "index.jsp?wlanacname=test" + query
        body = client._build_login_payload(url, LOGIN_HTML)
        return parse_qs(body.decode("ascii"), keep_blank_values=True)

    def test_campus_password_matches_browser_vectors(self):
        cases = [
            (PASSWORD, "&mac=" + MAC, WITH_MAC),
            (PASSWORD, "", MISSING_MAC),
            (PASSWORD, "&mac=", MISSING_MAC),
            (PASSWORD, "&MAC=02%3A12%3A34%3A56%3A78%3A9A", ESCAPED_MAC),
            (PASSWORD, "&mac=&mAc=a+b%2521", "ba21a4b399919232b37207a7107f5c8b 5b44c77f7240ee7998161e8ccd7dca94"),
            ("PortalDemo123" * 4, "&mac=test", MULTI_BLOCK),
            ("A中🟢7", "", "93afbf016075220379068a8251e79f20 a92f318d64a473a3d1300a510232237f"),
        ]
        for password, query, expected in cases:
            with self.subTest(password=password, query=query):
                fields = self.fields(password, query)
                self.assertEqual(fields["passwordEncrypt"], ["true"])
                # parse_qs removes the first layer of the portal's double encoding.
                self.assertEqual(fields["password"], [quote(expected, safe="")])

    def test_explicit_mac_keeps_precedence_over_location(self):
        fields = self.fields(query="&mac=different", mac=MAC)
        self.assertEqual(fields["password"], [quote(WITH_MAC, safe="")])

    def test_operator_password_is_encrypted_separately_without_campus_mac(self):
        for password, expected in [("SecondKey!7", "43defb007150e5f6bc2a500c7cb1256b"), ("运营商🔑", "896c1f8100ab68fe7cbdcc1a490ee0fc")]:
            with self.subTest(password=password):
                fields = self.fields(query="&mac=" + MAC, operator_password=password)
                self.assertEqual(fields["operatorPwd"], [expected])
        self.assertEqual(self.fields()["operatorPwd"], [""])

    def test_plaintext_mode_preserves_typed_values(self):
        fields = self.fields("Example123", operator_password="Other123", password_encrypt=False)
        self.assertEqual(fields["passwordEncrypt"], ["false"])
        self.assertEqual(fields["password"], ["Example123"])
        self.assertEqual(fields["operatorPwd"], ["Other123"])
