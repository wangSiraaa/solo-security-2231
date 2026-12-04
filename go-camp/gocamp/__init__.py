"""go-camp：小棋盘整盘同形禁例的离线裁判参考实现。"""
from .board import BLACK, WHITE, Board, IllegalMove, Play
from .game import GameRecord, RepetitionViolation
from .arbiter import Arbiter, OfflineJudge, PENDING, QuotaExceeded, ScopeViolation
from .attestation import ALLOWED, FORBIDDEN, Attestation, AttestationError
from .search import find_repetition_pair, verify_pair

__all__ = [
    "BLACK", "WHITE", "Board", "IllegalMove", "Play",
    "GameRecord", "RepetitionViolation",
    "Arbiter", "OfflineJudge", "PENDING", "QuotaExceeded", "ScopeViolation",
    "ALLOWED", "FORBIDDEN", "Attestation", "AttestationError",
    "find_repetition_pair", "verify_pair",
]
