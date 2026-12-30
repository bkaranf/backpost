"""Constants for Backpost metrics."""

# The active replicated_game_state_name is not a constant: it is an index into each
# replay's own name table (53 on sample.replay, 54 on sample2.replay). It is derived
# per replay in backpost.metrics.active_game_state.

BOOST_MAX_RAW = 255.0        # boost_amount is raw 0-255; percent = raw * 100 / 255
SUPERSONIC_SPEED = 2200.0    # uu/s (BC_SPEED)

DEFAULT_PLAYLISTS = frozenset({10, 11, 13})  # ranked duel, ranked doubles, ranked standard
# A replay under MIN_TOTAL_SECONDS of play is skipped ("too short"); a read game under AVERAGE_MIN_SECONDS of play
# (games.duration_s: a forfeit, an early end) keeps its stats but stays out of every average (owner 2026-12-11)
MIN_TOTAL_SECONDS = 90.0                 # header TotalSecondsPlayed (else frame play seconds) lower bound
AVERAGE_MIN_SECONDS = 180.0              # play seconds a read game needs to count in the averages
ONLINE_MATCH_TYPE = "Online"

PRIVATE_PLAYLIST = 6
# No replay is fetched or expected for: private, offline season / exhibition (7, 8), training (9, 20, 21),
# workshop (19), LAN (24)
NO_REPLAY_PLAYLISTS = frozenset({PRIVATE_PLAYLIST, 7, 8, 9, 19, 20, 21, 24})
