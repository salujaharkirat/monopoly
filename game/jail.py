from game.models import GamePlayer

JAIL_POSITION = 10
BAIL_AMOUNT = 50
# Failed attempts to roll doubles before the fine is forced.
MAX_JAIL_TURNS = 3


def send_to_jail(player: GamePlayer):
  """
  Send `player` to jail - landing on Go To Jail, drawing the matching card,
  or rolling doubles three times in a row.

  Resets `doubles_count` and `has_rolled` since the turn that (maybe) caused
  this ends regardless, and a clean slate is needed for whenever this player
  is next able to roll (after paying bail / using a card). `jail_turns`
  restarts so the three-attempt count begins fresh.
  """
  player.position = JAIL_POSITION
  player.is_in_jail = True
  player.doubles_count = 0
  player.has_rolled = False
  player.jail_turns = 0
  player.save()


def release_from_jail(player: GamePlayer):
  """
  Let `player` out, however they earned it: bail, a card, doubles, or the
  forced fine on the third failed attempt. Does not move them.
  """
  player.is_in_jail = False
  player.jail_turns = 0
  player.save()
