"""`godspeed-crypto-bot go-live`: the one way real money gets switched on, and only by the person typing.

It checks everything that can be checked first (nothing is written if anything fails), prints the exact
confirmation sentence (network, account, API wallet, the most the bot may use, the strategy and for a strategy file
its fingerprint), reads ONE line typed on the
terminal, and only an exact match writes the confirmation file. Standard input that is not a terminal is
refused. After the file is written the bot's own preflight runs once more in live mode; only when that is clean
does the configuration change to mode = "live". The bot itself never writes the confirmation file, and the
trading gate (keys.live_problems) is the same one every trading command asks.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import config, configure, eligibility, godspeed, keys, strategy_file
from .config import ADDRESS
from .names import DISPLAY_NAME, NAME

WRAPPER = f"/usr/local/sbin/{NAME}"


class NotDone(Exception):
    """A plain sentence for the person; nothing was written."""


def _preflight(run, cfg, config_path, *args):
    mode = [] if "--ict" in args else ["--mode", "live"]  # the ICT book's check does not depend on the daily mode
    code, out, err = run([WRAPPER, "--config", str(config_path), *mode, "preflight", *args], timeout=300)
    return code, (out or "") + (err or "")


def go_live_ict(cfg, config_path, stdin=None, stdout=None, ask=input, run=godspeed.sh, say=print) -> str:
    """The ICT book's own go-live: the same typed sentence and the same care, for play money on the practice exchange.
    Writes only ICT-LIVE-CONFIRMED.<network>; the daily book's confirmation, settings and mode are never touched.
    Returns the sentence typed. Raises NotDone with the reason otherwise."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    if not (stdin.isatty() and stdout.isatty()):
        raise NotDone("go-live must be run by you, typing in a terminal. It reads your own typed confirmation, "
                      "so it refuses input that is not a terminal, and nothing was changed.")
    if cfg.ict.mode != "live":
        raise NotDone(f"The ICT test is not set to trade on the practice exchange (run: {NAME} ict enable --mode live "
                      "--network testnet), so there is nothing to confirm.")
    if cfg.ict.network != "testnet":
        raise NotDone(config.ICT_MAINNET_REFUSAL)
    master = keys.ict_master(cfg)
    if not ADDRESS.match(master or ""):
        raise NotDone("The practice account's address is not set: it is your Hyperliquid account address "
                      f"(run: {NAME} configure --master <address>, or {NAME} ict enable --master <address>).")
    conflict = keys.ict_daily_conflict(cfg)
    if conflict:
        raise NotDone(f"The ICT test may not trade on the practice exchange now: {conflict}.")
    problems = eligibility.problems(cfg)
    if problems:
        raise NotDone(problems[0])
    agent_file = keys.address_path(cfg, cfg.ict.network)
    if not agent_file.is_file():
        raise NotDone(f"There is no key for {cfg.ict.network} yet (run: {NAME} keygen --network {cfg.ict.network}, "
                      "approve its address on Hyperliquid's practice site, then run go-live --ict again).")
    agent = agent_file.read_text(encoding="utf-8").strip()
    sentence = keys.ict_confirmation_text(cfg, agent).strip()
    confirm = Path(cfg.ict_confirm_file)
    if confirm.is_file() and confirm.read_text(encoding="utf-8").strip() == sentence:
        raise NotDone("The ICT test is already confirmed for the practice exchange with this account, key and money.")
    code, said = _preflight(run, cfg, config_path, "--ict", "--before-confirmation")
    if code != 0:
        raise NotDone("The bot's own check is not clean yet, so nothing was changed:" + chr(10) + said.strip())
    say("To let the ICT test trade play money on the practice exchange, type this whole sentence, exactly as it is, "
        "and press Enter:")
    say("")
    say(sentence)
    say("")
    typed = ask("> ")
    if typed.rstrip(chr(13) + chr(10)) != sentence:
        raise NotDone("That is not the same sentence, so nothing was changed.")
    confirm.parent.mkdir(parents=True, exist_ok=True)
    before = confirm.read_text(encoding="utf-8") if confirm.is_file() else None
    tmp = confirm.with_name(confirm.name + f".{os.getpid()}.tmp")
    tmp.write_text(sentence + chr(10), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, confirm)
    code, said = _preflight(run, cfg, config_path, "--ict")
    if code != 0:
        if before is None:
            confirm.unlink(missing_ok=True)
        else:
            confirm.write_text(before, encoding="utf-8")
        raise NotDone("The bot's final check failed, so the confirmation was taken back and nothing may trade:"
                      + chr(10) + said.strip())
    return sentence


def ict_offer(cfg):
    """A sentence offering the ICT book's go-live when it is set to live on the practice exchange and not yet confirmed
    (None otherwise). Printed after the daily go-live and by ``ict enable``."""
    if cfg.ict.mode != "live" or cfg.ict.network != "testnet":
        return None
    agent_file = keys.address_path(cfg, cfg.ict.network)
    if agent_file.is_file() and cfg.ict_confirm_file.is_file() and cfg.ict_confirm_file.read_text(
            encoding="utf-8").strip() == keys.ict_confirmation_text(cfg, agent_file.read_text(encoding="utf-8").strip()).strip():
        return None
    return (f"The ICT test is set to trade play money on the {cfg.ict.network} practice exchange and is not "
            f"confirmed yet. To confirm it, with its own sentence, run {NAME} go-live --ict in your own terminal.")


def go_live(cfg, config_path, stdin=None, stdout=None, ask=input, run=godspeed.sh, say=print) -> str:
    """Returns the sentence the person typed. Raises NotDone with the reason otherwise."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    if not (stdin.isatty() and stdout.isatty()):
        raise NotDone("go-live must be run by you, typing in a terminal. It reads your own typed confirmation, "
                      "so it refuses input that is not a terminal, and nothing was changed.")
    try:
        keys.strategy_in_sentence(cfg)
    except strategy_file.StrategyFileError as exc:
        raise NotDone("The strategy file cannot be used, so nothing was changed: " + " ".join(exc.problems)) from None
    agent_now = keys.address_path(cfg)
    if (cfg.mode == "live" and Path(cfg.confirm_file).is_file() and agent_now.is_file()
            and Path(cfg.confirm_file).read_text(encoding="utf-8") == keys.confirmation_text(
                cfg, agent_now.read_text(encoding="utf-8").strip())):
        # a renewed key, a new cap or another strategy make another sentence: those are confirmed again below
        raise NotDone(f"{DISPLAY_NAME} is already set to trade live on {cfg.network} with this strategy.")
    if not ADDRESS.match(cfg.master_address or ""):
        raise NotDone("master_address is not set: it is your Hyperliquid account address "
                      f"(run: {NAME} configure --master <address>).")
    if not cfg.cap_named:
        raise NotDone("You have not named the most the bot may use: live trading has no default "
                      f"(run: {NAME} configure --cap <USDC>).")
    problems = eligibility.problems(cfg)
    if problems:
        raise NotDone(problems[0])
    if cfg.ict.mode == "live" and cfg.ict.network == cfg.network:  # the ICT test's practice trades share this account
        code, out, _err = run([WRAPPER, "--config", str(config_path), "ict", "open"], timeout=60)
        try:
            count = int(json.loads(out or "{}").get("open", 0)) if code == 0 else None
        except (ValueError, TypeError, AttributeError):
            count = None
        if count is None or count > 0:
            raise NotDone("The ICT test " + ("could not be checked" if count is None else
                          f"still has {count} open practice trade(s) or safety stop(s) on {cfg.network}") +
                          f", and it shares this account's Bitcoin and Ether positions, so nothing was changed. "
                          f"Close it first: {NAME} ict close, then run go-live again.")
    agent_file = keys.address_path(cfg)
    if not agent_file.is_file():
        raise NotDone(f"There is no key for {cfg.network} yet (run: {NAME} keygen --network {cfg.network}, "
                      "approve its address on Hyperliquid, then run go-live again).")
    agent = agent_file.read_text(encoding="utf-8").strip()

    code, said = _preflight(run, cfg, config_path, "--before-confirmation")
    if code != 0:
        raise NotDone("The bot's own check is not clean yet, so nothing was changed:" + chr(10) + said.strip())

    sentence = keys.confirmation_text(cfg, agent).strip()
    say("To switch on real money, type this whole sentence, exactly as it is, and press Enter:")
    say("")
    say(sentence)
    say("")
    typed = ask("> ")
    if typed.rstrip(chr(13) + chr(10)) != sentence:  # the sentence exactly; only the Enter is dropped
        raise NotDone("That is not the same sentence, so nothing was changed.")

    # The pre-check above was clean and the person has typed the sentence; the file is written, the bot's own check
    # runs once more with it, and only then does the configuration say live. If that last check fails, what was
    # there before (nothing, or the confirmation of an earlier key) is put back.
    confirm = Path(cfg.confirm_file)
    confirm.parent.mkdir(parents=True, exist_ok=True)
    before = confirm.read_text(encoding="utf-8") if confirm.is_file() else None
    tmp = confirm.with_name(confirm.name + f".{os.getpid()}.tmp")
    tmp.write_text(sentence + chr(10), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, confirm)
    code, said = _preflight(run, cfg, config_path)
    if code != 0:
        if before is None:
            confirm.unlink(missing_ok=True)
        else:
            confirm.write_text(before, encoding="utf-8")
        raise NotDone("The bot's final check failed, so the confirmation was taken back and nothing is live:"
                      + chr(10) + said.strip())
    configure.set_value(config_path, "mode", "live")
    return sentence
