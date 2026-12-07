"""Sentry SDK初期化モジュールのテスト

utils/sentry_init.py の初期化ライフサイクル（init / state / SDK例外 / 無効DSN警告）の単体テスト

Note: 機密データスクラブ関連テスト: test_sentry_scrub_events.py /
test_sentry_scrub_primitives.py / test_sentry_scrub_values.py /
test_sentry_transaction_span.py / test_sentry_scrub_event_helpers.py へ分割済み。

"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

import utils.sentry_init as sentry_module
from utils.sentry_init import init_sentry, is_sentry_initialized, reset_sentry_state
from utils.sentry_scrub_events import _before_send, _before_send_span

pytestmark = pytest.mark.unit


class TestInitSentry:
    """Sentry初期化のテスト"""

    def setup_method(self) -> None:
        """各テスト前に状態リセット"""
        reset_sentry_state()

    def teardown_method(self) -> None:
        """各テスト後に状態リセット"""
        reset_sentry_state()

    @patch("utils.sentry_init.get_settings")
    def test_init_when_disabled(self, mock_settings: MagicMock) -> None:
        mock_settings.return_value.sentry.enabled = False
        assert init_sentry() is False

    @patch("utils.sentry_init.get_settings")
    def test_init_with_empty_dsn(self, mock_settings: MagicMock) -> None:
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr("")
        assert init_sentry() is False

    @patch("utils.sentry_init.get_settings")
    def test_init_with_invalid_dsn_format(self, mock_settings: MagicMock) -> None:
        """無効なDSN形式の場合、非本番環境ではFalseを返す"""
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr("invalid-dsn")
        mock_settings.return_value.is_production_like.return_value = False  # 非本番環境 (#39)
        assert init_sentry() is False

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init")
    def test_init_with_valid_dsn(self, mock_sdk_init: MagicMock, mock_settings: MagicMock) -> None:
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"

        result = init_sentry()

        assert result is True
        mock_sdk_init.assert_called_once()

    @pytest.mark.parametrize(
        ("send_default_pii", "expected_data_collection"),
        [
            (
                False,
                # 実装の定数を参照せずリテラルで固定する。参照すると中身を緩めても通るため
                {
                    "user_info": False,
                    "http_bodies": [],
                    "graphql": {"document": False, "variables": False},
                    "gen_ai": {"inputs": False, "outputs": False},
                    "mcp": {"inputs": False, "outputs": False},
                    "database_query_data": False,
                    "queues": False,
                    "http_headers": {
                        "request": {
                            "mode": "denylist",
                            "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
                        }
                    },
                    "cookies": {
                        "mode": "denylist",
                        "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
                    },
                    "url_query_params": {
                        "mode": "denylist",
                        "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
                    },
                    "stack_frame_variables": {"mode": "denylist"},
                },
            ),
            (True, {}),
        ],
    )
    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init")
    def test_init_wires_scrub_hooks_and_pii_safe_defaults(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
        send_default_pii: bool,
        expected_data_collection: object,
    ) -> None:
        """error と span の scrub フック、および PII を送らない SDK 既定値を配線する。

        span は before_send を通らないため before_send_span が外れると span 名と
        attributes が scrub をバイパスする。attach_stacktrace / data_collection は
        sentry-sdk 3.x で既定が収集側へ倒れたため、明示が外れると PII 送信が増える。
        """
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.2
        mock_settings.return_value.sentry.send_default_pii = send_default_pii
        mock_settings.return_value.environment.value = "testing"

        assert init_sentry() is True

        call_kwargs = mock_sdk_init.call_args.kwargs
        assert call_kwargs["before_send"] is _before_send
        assert call_kwargs["before_send_span"] is _before_send_span
        assert call_kwargs["attach_stacktrace"] is False
        assert [type(i).__name__ for i in call_kwargs["disabled_integrations"]] == [
            "ArgvIntegration"
        ]
        assert call_kwargs["data_collection"] == expected_data_collection
        assert call_kwargs["profile_session_sample_rate"] == 0.2
        assert call_kwargs["profile_lifecycle"] == "trace"

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init")
    def test_double_init_prevented(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
    ) -> None:
        """二重初期化は防止される"""
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"

        assert init_sentry() is True
        assert init_sentry() is True

        assert mock_sdk_init.call_count == 1

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init")
    def test_concurrent_init_prevented(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
    ) -> None:
        """並行呼び出しでもSentry SDK初期化は1回に抑制される"""
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"

        def slow_init(**_: Any) -> None:
            time.sleep(0.01)

        mock_sdk_init.side_effect = slow_init

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: init_sentry(), range(8)))

        assert results == [True] * 8
        assert mock_sdk_init.call_count == 1


class TestSentryState:
    """Sentry状態管理のテスト"""

    def setup_method(self) -> None:
        """各テスト前に状態リセット"""
        reset_sentry_state()

    def teardown_method(self) -> None:
        """各テスト後に状態リセット"""
        reset_sentry_state()

    def test_is_initialized_default_false(self) -> None:
        assert is_sentry_initialized() is False

    def test_reset_state_works(self) -> None:
        # 状態を手動で変更（通常は非推奨だが、テスト用）
        import utils.sentry_init as sentry_module

        sentry_module._sentry_initialized = True
        assert is_sentry_initialized() is True

        reset_sentry_state()
        assert is_sentry_initialized() is False

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init")
    def test_state_persists_after_init(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
    ) -> None:
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"

        init_sentry()
        assert is_sentry_initialized() is True


class TestSdkExceptionHandling:
    """SDK例外ハンドリングのテスト（C-04）"""

    def setup_method(self) -> None:
        """各テスト前に状態リセット"""
        reset_sentry_state()

    def teardown_method(self) -> None:
        """各テスト後に状態リセット"""
        reset_sentry_state()

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init", side_effect=RuntimeError("SDK init failed"))
    def test_sdk_init_exception_returns_false(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
    ) -> None:
        """sentry_sdk.init()が例外を投げた場合、非本番環境ではFalseを返す"""
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"
        mock_settings.return_value.is_production_like.return_value = False  # 非本番環境 (#39)

        result = init_sentry()

        assert result is False
        assert is_sentry_initialized() is False
        mock_sdk_init.assert_called_once()

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init", side_effect=ValueError("Invalid configuration"))
    def test_sdk_init_value_error_returns_false(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
    ) -> None:
        """sentry_sdk.init()がValueErrorを投げた場合、非本番環境ではFalseを返す"""
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"
        mock_settings.return_value.is_production_like.return_value = False  # 非本番環境 (#39)

        result = init_sentry()

        assert result is False
        assert is_sentry_initialized() is False

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init", side_effect=ConnectionError("Network error"))
    def test_sdk_init_exception_logs_warning(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
    ) -> None:
        """SDK例外時は _logger.warning が常時出る（非本番環境, SENTRY_DEBUG 非依存）
        warnings.warn → _logger.warning に変更（filterwarnings('error') 環境での DSN 漏洩防止）
        """
        import utils.sentry_init as sentry_module

        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"
        mock_settings.return_value.is_production_like.return_value = False  # 非本番環境 (#39)

        with patch.object(sentry_module._logger, "warning") as mock_warn:
            result = init_sentry()

            assert result is False
            mock_warn.assert_called_once()
            call_kwargs = mock_warn.call_args
            # error_type に例外クラス名が含まれる（DSN 値は含まない）
            assert call_kwargs[0][0] == "sentry_init_failed"
            assert call_kwargs[1]["error_type"] == "ConnectionError"
            assert call_kwargs[1]["error_module"] == "builtins"

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init", side_effect=ValueError("Invalid configuration"))
    def test_sdk_init_exception_raises_in_production(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
    ) -> None:
        """本番環境でSDK例外が発生した場合はRuntimeErrorを発生させる

        Security Rationale:
            本番環境でSentry初期化失敗を黙って無視すると、
            エラー監視が機能しない状態で運用が続行される。
            Fail-Fast原則により、明示的に失敗させる。
        """
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "production"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "production"
        mock_settings.return_value.is_production_like.return_value = True  # 本番環境 (#39)

        with pytest.raises(RuntimeError) as exc_info:
            init_sentry()

        assert "Sentry initialization failed in production" in str(exc_info.value)
        assert "ValueError" in str(exc_info.value)
        assert is_sentry_initialized() is False

    @patch("utils.sentry_init.get_settings")
    @patch("sentry_sdk.init", side_effect=RuntimeError("SDK init failed"))
    def test_init_sentry_logger_failure_falls_back_to_stderr(
        self,
        mock_sdk_init: MagicMock,
        mock_settings: MagicMock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # 非本番環境・有効なDSN設定で except Exception 経路に誘導
        """非本番環境でSDK初期化失敗後、_logger.warning自体が例外を出した場合にstderrへフォールバックする"""
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "testing"
        mock_settings.return_value.sentry.traces_sample_rate = 0.1
        mock_settings.return_value.sentry.profiles_sample_rate = 0.1
        mock_settings.return_value.sentry.send_default_pii = False
        mock_settings.return_value.environment.value = "testing"
        mock_settings.return_value.is_production_like.return_value = False  # 非本番環境

        import utils.sentry_init as sentry_module

        # _logger.warning が例外を出すことでstderrフォールバック経路を強制
        with patch.object(
            sentry_module._logger,
            "warning",
            side_effect=RuntimeError("logger broken"),
        ):
            result = init_sentry()

        assert result is False
        captured = capsys.readouterr()
        assert "[SENTRY_WARN]" in captured.err
        assert "sentry_init_failed" in captured.err
        assert "original_error_type=RuntimeError" in captured.err
        assert "original_error_module=builtins" in captured.err
        assert "logger_error_type=RuntimeError" in captured.err

    @patch("utils.sentry_init.get_settings")
    def test_import_error_raises_in_production(self, mock_settings: MagicMock) -> None:
        """本番環境でsentry-sdk未インストールの場合はRuntimeErrorを発生させる

        Security Rationale:
            本番環境でSentry SDKがインストールされていないと、
            エラー監視が完全に無効化される。依存関係漏れの早期検出のため、
            Fail-Fast原則により明示的に失敗させる。
        """
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "production"
        mock_settings.return_value.is_production_like.return_value = True  # 本番環境 (#39)

        # sentry_sdkのimportをモックしてImportErrorを発生させる
        import builtins

        original_import = builtins.__import__

        def mock_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "sentry_sdk":
                raise ImportError("No module named 'sentry_sdk'")
            return original_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=mock_import):
            with pytest.raises(RuntimeError) as exc_info:
                init_sentry()

        assert "Sentry SDK not installed in production" in str(exc_info.value)
        assert "Add 'sentry-sdk' to dependencies" in str(exc_info.value)
        assert is_sentry_initialized() is False

    @patch("utils.sentry_init.get_settings")
    def test_import_error_returns_false_in_dev(self, mock_settings: MagicMock) -> None:
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "development"
        mock_settings.return_value.is_production_like.return_value = False  # 開発環境 (#39)

        # sentry_sdkのimportをモックしてImportErrorを発生させる
        import builtins

        original_import = builtins.__import__

        def mock_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "sentry_sdk":
                raise ImportError("No module named 'sentry_sdk'")
            return original_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=mock_import):
            result = init_sentry()

        assert result is False
        assert is_sentry_initialized() is False

    @patch("utils.sentry_init.get_settings")
    def test_import_error_logger_failure_falls_back_with_original_error(
        self,
        mock_settings: MagicMock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """ImportError 経路の stderr fallback に元例外型を含める。"""
        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr(
            "https://abc123@o456.ingest.us.sentry.io/789",
        )
        mock_settings.return_value.sentry.environment = "development"
        mock_settings.return_value.is_production_like.return_value = False

        import builtins

        original_import = builtins.__import__

        def mock_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "sentry_sdk":
                raise ImportError("No module named 'sentry_sdk'")
            return original_import(name, *args, **kwargs)

        with (
            patch.object(builtins, "__import__", side_effect=mock_import),
            patch.object(
                sentry_module._logger,
                "warning",
                side_effect=RuntimeError("logger broken"),
            ),
        ):
            result = init_sentry()

        assert result is False
        captured = capsys.readouterr()
        assert "sentry_sdk_not_installed" in captured.err
        assert "original_error_type=ImportError" in captured.err
        assert "original_error_module=builtins" in captured.err
        assert "logger_error_type=RuntimeError" in captured.err


class TestInvalidDsnWarning:
    """無効DSN/SDK例外時の init_sentry 警告挙動のテスト（警告は常時発火）"""

    def setup_method(self) -> None:
        """各テスト前に状態リセット"""
        reset_sentry_state()

    def teardown_method(self) -> None:
        """各テスト後に状態リセット"""
        reset_sentry_state()

    @patch("utils.sentry_init.get_settings")
    def test_invalid_dsn_logs_warning_with_error_details(self, mock_settings: MagicMock) -> None:
        """無効なDSNは SDK 例外として捕捉され _logger.warning を常時発火する

        Note: DSN_PATTERN削除後、DSN検証はSDKに委任。
        SDKがBadDsn例外を投げると、except節でキャッチされ _logger.warning を出力。
        非本番環境のみ（本番環境ではRuntimeError発生）。
        警告は SENTRY_DEBUG に依存せず常時出力される
        （warnings.warn → _logger.warning, filterwarnings('error') 環境での DSN 漏洩防止）。
        """
        import utils.sentry_init as sentry_module

        mock_settings.return_value.sentry.enabled = True
        mock_settings.return_value.sentry.dsn = SecretStr("invalid-dsn")
        mock_settings.return_value.is_production_like.return_value = False  # 非本番環境 (#39)

        with patch.object(sentry_module._logger, "warning") as mock_warn:
            result = init_sentry()

            assert result is False
            mock_warn.assert_called_once()
            call_kwargs = mock_warn.call_args
            # DSN検証はSDKに委任（BadDsn例外 → _logger.warning 出力）
            assert call_kwargs[0][0] == "sentry_init_failed"
            # BadDsn は sentry_sdk.utils に定義されている
            assert call_kwargs[1]["error_module"] == "sentry_sdk.utils"
            assert call_kwargs[1]["error_type"] == "BadDsn"
