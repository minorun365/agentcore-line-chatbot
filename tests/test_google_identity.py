"""Google の鍵を保管庫から受け取る（無ければ許可のやり直しを求める）。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))

import google_identity as gi  # noqa: E402


class AccessTokenTest(unittest.TestCase):
    def setUp(self):
        gi.forget()

    def client(self, token):
        client = mock.MagicMock()
        client.get_workload_access_token_for_user_id.return_value = {"workloadAccessToken": "w"}
        client.get_resource_oauth2_token.return_value = {"accessToken": token} if token else {"authorizationUrl": "u"}
        return client

    def test_token_is_cached(self):
        client = self.client("t")
        with mock.patch.object(gi.boto3, "client", return_value=client):
            self.assertEqual(gi.access_token(), "t")
            self.assertEqual(gi.access_token(), "t")
        self.assertEqual(client.get_resource_oauth2_token.call_count, 1)
        kwargs = client.get_resource_oauth2_token.call_args.kwargs
        self.assertEqual((kwargs["scopes"], kwargs["customParameters"]), (gi.SCOPES, gi.CUSTOM))

    def test_missing_token_needs_consent(self):
        with mock.patch.object(gi.boto3, "client", return_value=self.client("")):
            with self.assertRaises(gi.NeedsConsent):
                gi.access_token()

    def test_login_hint_is_optional(self):
        self.assertEqual(gi.CUSTOM["access_type"], "offline")
        self.assertEqual("login_hint" in gi.CUSTOM, bool(gi.LOGIN_HINT))


if __name__ == "__main__":
    unittest.main()
