"""Fixed user-facing diagnostics, without echoing transport exception details."""

from __future__ import annotations

import subprocess


def diagnose(exc: Exception, stage: str) -> dict[str, str]:
    """Translate known local reasons; unknown exceptions use a safe fallback."""
    reasons = {
        "start not confirmed; no retry": ("start_unconfirmed", "印刷開始を確認できませんでした。", "本体で開始済みか確認してください。結果不明のプレートは自動で再予約しません。"),
        "print completion not confirmed": ("completion_timeout", "監視時間内に印刷完了を確認できませんでした。", "本体の進行状況を確認し、長時間の印刷では起動時の --timeout を延長してください。"),
        "printer telemetry lost": ("telemetry_lost", "プリンタの状態が届かなくなりました。", "PCとプリンタの接続を確認し、本体で印刷結果を確認してください。"),
        "no fresh printer status": ("status_timeout", "最新の状態を取得できませんでした。", "プリンタの電源・LAN設定を確認して、状態を再取得してください。"),
        "printer is not idle": ("printer_busy", "プリンタが使用中です。", "印刷終了を待つか、現在の印刷からの引き継ぎを選んでください。"),
        "printer has an unresolved error": ("printer_error", "プリンタに未解決のエラーがあります。", "本体の表示を確認し、原因を解消してください。"),
        "printer reported a print error": ("printer_error", "プリンタが印刷エラーを報告しました。", "本体の表示と造形物を確認してから、未投入分を再予約してください。"),
        "printer is reporting a different or unidentified job": ("job_changed", "監視対象と異なる印刷を検出しました。", "本体で現在のジョブを確認してください。後続の投入は停止しています。"),
        "printer job identity changed": ("job_changed", "監視中に印刷ジョブが切り替わりました。", "本体で現在のジョブと印刷結果を確認してください。"),
        "print became idle without confirmed completion": ("completion_unknown", "正常終了を確認できないまま待機状態になりました。", "本体と造形物を確認し、結果不明のプレートを再印刷するか判断してください。"),
        "print stopped in PAUSE; queue will not advance": ("printer_paused", "プリンタが一時停止しました。", "本体で停止理由を確認してください。後続の投入は停止しています。"),
        "print stopped in FAILED; queue will not advance": ("print_failed", "印刷が失敗しました。", "本体と造形物を確認してから、未投入分を再予約してください。"),
        "printer monitoring reconnection failed; queue will not advance": ("reconnect_failed", "監視用の接続を復旧できませんでした。", "LAN接続と本体の印刷結果を確認してください。開始命令は再送していません。"),
        "prepared archive changed after validation": ("archive_changed", "検証後に印刷データが変更されました。", "元のファイルから準備・検証をやり直してください。"),
        "no active print to adopt; nothing will be started": ("no_active_print", "引き継げる実行中の印刷がありません。", "状態を取得し、通常の開始か引き継ぎかを選び直してください。"),
    }
    reason = reasons.get(str(exc))
    if reason is None:
        if stage == "configuration":
            reason = ("configuration", "接続設定を読み込めませんでした。", "config.toml または環境変数の接続情報とポートを確認してください。")
        elif stage == "connect":
            reason = ("connection", "プリンタに接続できませんでした。", "電源・LAN設定・アクセスコードと、PCからの接続を確認してください。")
        elif isinstance(exc, subprocess.CalledProcessError):
            reason = ("slicer_failed", "スライスに失敗しました。", "入力とプロファイルを確認し、準備先の slicer.log を確認してください。")
        elif isinstance(exc, subprocess.TimeoutExpired):
            reason = ("slicer_timeout", "スライスが制限時間を超えました。", "Bambu Studioで入力を確認し、スライス済み3MFの使用を検討してください。")
        elif stage == "prepare":
            reason = ("preparation", "準備・検証に失敗しました。", "入力ファイル、AMS割当て、スライサー設定を確認してください。")
        elif isinstance(exc, OSError):
            reason = ("communication_or_storage", "通信またはファイル操作に失敗しました。", "接続・保存先の空き容量と、本体での印刷結果を確認してください。")
        else:
            reason = ("operation_failed", "処理を完了できませんでした。", "設定と本体の状態を確認してから、未投入分を再予約してください。")
    return dict(zip(("code", "message", "action"), reason))
