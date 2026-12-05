#!/usr/bin/env python3
"""Общие претензии (.claim) драйверов агентов.

Claim создаётся атомарно (O_CREAT|O_EXCL) и хранит одну строку о владельце:
'v1 <хост> <boot_id> <pid> <имя скрипта> <время> <uuid>'. Чужой claim
снимается сам, когда владелец точно мёртв:
- тот же хост и та же загрузка: процесса с этим pid и этим скриптом нет
  (/proc/<pid>/cmdline); живой владелец не протухает при любом mtime —
  после сна машины таймауты subprocess идут по монотонным часам;
- тот же хост, другая загрузка: была перезагрузка;
- иначе (другой хост, нет /proc, нет boot_id, claim старого формата —
  пустой файл, или claim между созданием и записью строки): только по
  возрасту, mtime старше ttl.
os.kill не используется нигде: на Windows os.kill(pid, 0) — это
TerminateProcess.

Протухший claim не удаляется напрямую (os.remove гонится со слотом, который
его только что перехватил): он переименовывается во временное имя, и только
если это тот самый файл (inode, mtime, размер), захват повторяется через
O_EXCL. Чужой свежий claim, утащенный по ошибке, ставится обратно. Перехват
идёт под коротким замком <claim>.lock: одновременно его делает один слот.

Claim — не отметка «сделано»: проверка готовности задания в каждом драйвере
идёт до захвата и повторяется после него.
"""

import os
import socket
import sys
import time
import uuid

# Запас к таймауту агента для правила по возрасту, с.
MARGIN = 900
# Возраст брошенного замка перехвата (.claim.lock), если владельца нельзя
# проверить по /proc; живой замок держится микросекунды.
LOCK_TTL = 60
# Сколько захватов за прогон не удалось из-за чужих живых claim.
busy = 0


def _boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _host():
    try:
        return socket.gethostname() or ""
    except OSError:
        return ""


def _script():
    return os.path.basename(sys.argv[0] if sys.argv and sys.argv[0] else "")


def _me():
    # Пустые поля пишутся как «-»: иначе split() сдвинул бы pid и скрипт.
    return "v1 %s %s %d %s %.3f %s\n" % (
        _host() or "-", _boot_id() or "-", os.getpid(), _script() or "-",
        time.time(), uuid.uuid4().hex)


def _alive(pid, script):
    """True — процесс жив и это наш скрипт, False — мёртв (или pid занят
    чужим процессом), None — проверить нельзя (нет /proc)."""
    if not os.path.isdir("/proc/self"):
        return None
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as fh:
            cmdline = fh.read()
    except OSError:
        return False
    return os.fsencode(script) in cmdline


def _parse(text):
    """-> (хост, boot_id, pid, скрипт) или None для не-v1 строки."""
    if not text.startswith("v1 "):
        return None
    parts = text.split()
    if len(parts) < 7:
        return None
    try:
        pid = int(parts[3])
    except ValueError:
        return None
    host, boot = (("" if p == "-" else p) for p in parts[1:3])
    script = " ".join(parts[4:-2])
    return host, boot, pid, ("" if script == "-" else script)


def _is_stale(path, st, ttl):
    """-> (протух, причина)."""
    by_age = time.time() - st.st_mtime > ttl
    age_reason = "старше %d с" % ttl
    try:
        with open(path, "rb") as fh:
            text = fh.read(4096).decode("utf-8", "replace")
    except OSError:
        text = ""
    rec = _parse(text)
    if rec is None:
        # Пустой claim старого кода или claim между созданием и записью.
        return by_age, age_reason
    host, boot, pid, script = rec
    my_boot = _boot_id()
    if host and host == _host() and boot:
        if boot == my_boot:
            alive = _alive(pid, script) if script else None
            if alive is True:
                return False, ""
            if alive is False:
                return True, "процесс %d завершён" % pid
            return by_age, age_reason
        if my_boot:
            return True, "перезагрузка"
    return by_age, age_reason


def _excl(path):
    """Один атомарный захват; FileExistsError — занято."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        os.write(fd, _me().encode("utf-8"))
    finally:
        os.close(fd)


def _ident(st):
    return st.st_ino, st.st_mtime_ns, st.st_size


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _take_over(path, st):
    """Убрать протухший файл path, если это всё ещё тот, что судили (st).
    Не os.remove: тот гонится со слотом, который файл только что перехватил."""
    try:
        if _ident(os.stat(path)) != _ident(st):
            return False    # на месте уже другой файл — его не трогаем
    except FileNotFoundError:
        return False
    tmp = "%s.stale.%d.%s" % (path, os.getpid(), uuid.uuid4().hex)
    try:
        os.rename(path, tmp)
    except FileNotFoundError:
        return False        # его уже перехватил другой слот
    try:
        moved = os.stat(tmp)
    except OSError:
        moved = None
    if moved is None or _ident(moved) != _ident(st):
        # Утащили чужой свежий файл (его создали после нашего stat) — вернуть.
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass    # на месте уже новый файл
        except (AttributeError, NotImplementedError, OSError):
            # ФС без жёстких ссылок. rename на POSIX затёр бы новый файл,
            # поэтому только когда место свободно.
            if not os.path.exists(path):
                try:
                    os.rename(tmp, path)
                except OSError:
                    pass
        _remove(tmp)
        return False
    _remove(tmp)
    return True


def _lock(lock):
    """Замок перехвата протухшего claim: перехватывает один слот за раз.
    Без него возврат утащенного свежего claim (rename + link) оставлял окно,
    в которое третий слот создавал claim через O_EXCL, и владельцев
    становилось два. Замок держится микросекунды; замок умершего слота
    снимается по тем же правилам, что и claim."""
    for _ in range(2):
        try:
            _excl(lock)
            return True
        except FileExistsError:
            pass
        try:
            st = os.stat(lock)
        except FileNotFoundError:
            continue
        if not _is_stale(lock, st, LOCK_TTL)[0] or not _take_over(lock, st):
            return False
    return False


def claim(path, ttl, say=None):
    """Захватить задание: True — claim наш, False — его держит живой владелец."""
    global busy
    st = None
    for _ in range(2):
        try:
            _excl(path)
            return True
        except FileExistsError:
            pass
        try:
            st = os.stat(path)
            break
        except FileNotFoundError:
            st = None   # claim сняли между попытками — пробуем ещё раз
    if st is None:
        busy += 1
        return False
    stale, reason = _is_stale(path, st, ttl)
    if not stale:
        busy += 1
        return False
    lock = path + ".lock"
    if not _lock(lock):
        # Этот claim прямо сейчас перехватывает другой слот.
        busy += 1
        return False
    try:
        if not _take_over(path, st):
            busy += 1
            return False
        if say:
            say("снят протухший claim: %s" % reason)
        try:
            _excl(path)
            return True
        except FileExistsError:
            busy += 1
            return False
    finally:
        _remove(lock)


def release(path):
    _remove(path)


def reset():
    global busy
    busy = 0
