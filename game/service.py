import functools
import logging
import random

from django.db import transaction

from game import bank, turn_order, bankruptcy, jail, mortgage, preconditions
from game.game_over import check_game_over
from game.game_player import resolve as resolve_game_player
from game.property_queries import (
  group_has_houses,
  group_has_mortgage,
  other_house_counts,
  owns_entire_group,
)
from game.enums import SquareType
from game.strategies.square_strategy import SquareStrategyFactory

from .exceptions import (
  BuildRuleViolation,
  GameError,
  GameNotFound,
  InsufficientFunds,
  InvalidAction,
  InvalidGameState,
  NoJailCardsAvailable,
  NotAuthorized,
  MortgageRuleViolation,
  NotPropertyOwner,
  PlayerNotFound,
  PropertyAlreadyOwned,
  PropertyNotFound,
  PropertyNotPurchasable,
  SquareNotFound,
)
from .models import Game, Player, Square, Property
from .serializer import GameDetailSerializer

logger = logging.getLogger(__name__)


def service_result(func):
  """Convert `GameError` into the ``{'success': False}`` response shape.

  Only `GameError` is caught. Every other exception is a bug and propagates to
  the caller, so it surfaces as a traceback instead of being handed to the
  player as if it were a rule violation.
  """
  @functools.wraps(func)
  def wrapper(*args, **kwargs):
    try:
      return func(*args, **kwargs)
    except GameError as exc:
      logger.info(f"{func.__name__} refused: {exc}")
      return {
        'success': False,
        'message': str(exc),
        'error': type(exc).__name__,
        **exc.payload,
      }
  return wrapper


def _get_game(game_id):
  try:
    return Game.objects.get(id=game_id)
  except Game.DoesNotExist:
    raise GameNotFound('Game not found')


def _get_player(player_id):
  try:
    return Player.objects.get(id=player_id)
  except Player.DoesNotExist:
    raise PlayerNotFound('Player not found')


class GameService:
  @staticmethod
  @service_result
  @transaction.atomic
  def start_game(game_id, player_id):
    game = _get_game(game_id)
    player = _get_player(player_id)

    if player != game.created_by:
      raise NotAuthorized('Only creator can start the game')

    can_start, error_message = game.can_start()
    if not can_start:
      raise InvalidGameState(error_message)

    game.start_game()

    for square in Square.objects.all():
      Property.objects.create(
          square=square,
          game=game,
          owner=None,
          houses=0,
          is_mortgaged=False
      )

    return {
      'success': True,
      'message': 'Game started successfully',
      'game_state': GameService.get_game_state(game_id)
    }

  @staticmethod
  @service_result
  def get_game_state(game_id):
    """Get current game state as dictionary.

    Raises `GameNotFound` rather than returning None, so a missing game can
    never be mistaken for an empty one.
    """
    try:
      game = Game.objects.prefetch_related('game_players__player__user').get(id=game_id)
    except Game.DoesNotExist:
      raise GameNotFound('Game not found')

    return {
      'id': game.id,
      'name': game.name,
      'state': game.state,
      'current_player_index': game.current_player_index,
      'turn_number': game.turn_number,
      'players': [
          {
            'id': game_player.player.id,
            'username': game_player.player.user.username,
            'money': game_player.money,
            'position': game_player.position,
            'is_in_jail': game_player.is_in_jail,
            'is_active': game_player.is_active
          }
          for game_player in game.game_players.all()
      ],
      'player_count': game.players.count(),
      'max_players': game.max_players,
      'min_players': game.min_players,
      'created_by': game.created_by.user.username,
      'created_at': game.created_at.isoformat(),
      'updated_at': game.updated_at.isoformat()
    }

  @staticmethod
  @service_result
  @transaction.atomic
  def roll_dice(game_id, player_id):
    try:
      game = Game.objects.select_related('created_by').prefetch_related('players').get(id=game_id)
    except Game.DoesNotExist:
      raise GameNotFound('Game not found')
    
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_active(game_player)
    preconditions.require_not_rolled(game_player)

    dice1 = random.randint(1, 6)
    dice2 = random.randint(1, 6)
    total = dice1 + dice2
    is_doubles = dice1 == dice2
    old_position = game_player.position

    # A jailed player's roll is an attempt to escape: it either frees them
    # (and they move this roll), or it ends their turn where they stand.
    left_jail = False
    if game_player.is_in_jail:
      stayed = GameService._try_to_leave_jail(game, game_player, dice1, dice2)
      if stayed is not None:
        return stayed
      left_jail = True

    if left_jail:
      # Rolling out of jail never earns another roll, even on doubles.
      game_player.doubles_count = 0
      game_player.has_rolled = True
    else:
      game_player.doubles_count = game_player.doubles_count + 1 if is_doubles else 0
      # Doubles earn another roll this same turn; anything else uses it up -
      # end_turn clears this again once the player is done.
      game_player.has_rolled = not is_doubles

    if is_doubles and game_player.doubles_count >= 3:
      jail.send_to_jail(game_player)
      turn_order.advance_turn(game)

      return {
        'success': True,
        'data': {
          'dice': {
            'dice1': dice1,
            'dice2': dice2,
            'is_doubles': is_doubles,
            'old_position': old_position,
            'new_position': jail.JAIL_POSITION,
            'passed_go': False,
            'total': total,
          },
          'square_result': {
            'message': 'Rolled doubles 3 times in a row - go to Jail!',
            'sent_to_jail': True,
          },
          'game_state': GameDetailSerializer(game).data
        }
      }

    # Calculate new position
    new_position = (old_position + total) % 40

    # Check if passed GO
    passed_go = new_position < old_position

    # Update player position
    game_player.position = new_position

    if passed_go:
      game_player.money += 200
    game_player.save()

    try:
      square = Square.objects.get(position=new_position)
    except Square.DoesNotExist:
      raise SquareNotFound(f'No square configured at position {new_position}')

    square_result = GameService.handle_square_landing(game_player, square, game, total)

    if square_result.get('is_bankrupt', False):
      turn_order.advance_turn(game)
      return {
        'success': False,
        'data': {},
        'is_bankrupt': True,
        'message': square_result['message'],
        **(check_game_over(game) or {})
      }

    # Landing in jail ends the turn even on doubles - the doubles bonus never
    # applies once you're sent to jail. game_player.is_in_jail is only True if
    # this roll just caused it: a player who started the roll in jail either
    # got out of it above or already returned from _try_to_leave_jail.
    if game_player.is_in_jail:
      turn_order.advance_turn(game)

    return {
      'success': True,
      'data': {
        'dice': {
          'dice1': dice1,
          'dice2': dice2,
          'is_doubles': is_doubles,
          'old_position': old_position,
          'new_position': new_position,
          'passed_go': passed_go,
          'total': total,
        },
        'square_result': square_result,
        'game_state': GameDetailSerializer(game).data
      }
    }

  @staticmethod
  def _try_to_leave_jail(game, game_player, dice1, dice2):
    """
    One roll from inside jail.

    Doubles free the player. Anything else is a failed attempt: the player
    stays and their turn ends - except on the third failed attempt
    (`jail.MAX_JAIL_TURNS`), when they must pay bail and then move this roll.

    Returns `None` when the player is now free to move, otherwise the
    response `roll_dice` should send back (still in jail, or bankrupt).
    """
    total = dice1 + dice2
    dice = {
      'dice1': dice1,
      'dice2': dice2,
      'is_doubles': dice1 == dice2,
      'old_position': jail.JAIL_POSITION,
      'new_position': jail.JAIL_POSITION,
      'passed_go': False,
      'total': total,
    }

    if dice1 == dice2:
      jail.release_from_jail(game_player)
      return None

    game_player.jail_turns += 1

    if game_player.jail_turns < jail.MAX_JAIL_TURNS:
      game_player.save(update_fields=['jail_turns'])
      turn_order.advance_turn(game)
      return {
        'success': True,
        'data': {
          'dice': dice,
          'square_result': {
            'message': (
              f'No doubles - still in jail '
              f'({game_player.jail_turns}/{jail.MAX_JAIL_TURNS} attempts used)'
            ),
            'in_jail': True,
            'jail_turns': game_player.jail_turns,
          },
          'game_state': GameDetailSerializer(game).data
        }
      }

    # Third failure: the fine is compulsory, and the player then moves.
    result = bankruptcy.settle_debt(game_player, None, jail.BAIL_AMOUNT)

    if result['is_bankrupt']:
      turn_order.advance_turn(game)
      return {
        'success': False,
        'data': {},
        'is_bankrupt': True,
        'message': (
          f"{game_player.player.user.username} could not pay the "
          f"${jail.BAIL_AMOUNT} fine to leave jail"
        ),
        **(check_game_over(game) or {})
      }

    jail.release_from_jail(game_player)
    return None

  @staticmethod
  @service_result
  @transaction.atomic
  def pay_bail(game_id, player_id):
    """Pay $50 to leave jail. Does not roll - the player still calls
    roll_dice afterward, now unblocked."""
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_in_jail(game_player)

    result = bankruptcy.settle_debt(game_player, None, jail.BAIL_AMOUNT)

    if result['is_bankrupt']:
      turn_order.advance_turn(game)
      return {
        'success': False,
        'message': f'{player.user.username} went bankrupt paying ${result['paid_amount']}',
        'data': {},
        **(check_game_over(game) or {})
      }

    jail.release_from_jail(game_player)

    return {
      'success': True,
      'message': f'{player.user.username} paid $50 bail and is out of jail',
      'data': {
        'player_money': game_player.money,
      }
    }

  @staticmethod
  @service_result
  @transaction.atomic
  def use_jail_card(game_id, player_id):
    """Spend a Get Out of Jail Free card to leave jail. Does not roll - the
    player still calls roll_dice afterward, now unblocked."""
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_active(game_player)
    preconditions.require_in_jail(game_player)

    if game_player.get_out_of_jail_cards < 1:
      raise NoJailCardsAvailable('No Get Out of Jail Free cards held')

    game_player.get_out_of_jail_cards -= 1
    jail.release_from_jail(game_player)

    return {
      'success': True,
      'message': f'{player.user.username} used a Get Out of Jail Free card',
      'data': {
        'get_out_of_jail_cards': game_player.get_out_of_jail_cards,
      }
    }

  @staticmethod
  def handle_square_landing(game_player, square, game, dice_roll=0):
    result = {
      'square': square.position,
      'name': square.name,
      'type': square.square_type,
      'message': ''
    }

    strategy = SquareStrategyFactory.get_strategy(square.square_type)
    # dice_roll is needed for utility rent, which is a multiple of the roll.
    strategy_result = strategy.execute(game_player, square, game, dice_roll)

    return {**result, **strategy_result}

  @staticmethod
  @service_result
  @transaction.atomic
  def buy_property(game_id, player_id, property_id):
    """Buy a property"""
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_active(game_player)

    try:
      property_obj = Property.objects.select_related('square', 'owner').get(id=property_id, game=game)
    except Property.DoesNotExist:
      raise PropertyNotFound('Property not found')

    if property_obj.owner:
      raise PropertyAlreadyOwned('Property is already owned')

    if not property_obj.square:
      raise PropertyNotPurchasable('No square mapping found for property')

    # Check if this square can be purchased
    if property_obj.square.square_type not in [
        SquareType.PROPERTY,
        SquareType.RAIL_ROAD,
        SquareType.UTILITY
    ]:
      raise PropertyNotPurchasable(f'{property_obj.square.name} cannot be purchased')

    price = property_obj.square.price
    if price is None:
      raise PropertyNotPurchasable(f'{property_obj.square.name} does not have a valid price')

    if game_player.money < price:
      # TODO: Add auctioning later
      raise InsufficientFunds(
        f'Not enough money! Need ${price}, have ${game_player.money}'
      )

    # Check if player is on this property
    if game_player.position != property_obj.square.position:
      raise InvalidAction('You are not on this property')

    game_player.money -= price
    property_obj.set_owner(player)
    game_player.save()

    return {
      'success': True,
      'message': f'{player.user.username} bought {property_obj.square.name} for ${price}',
      'data': {
        'property_id': property_obj.id,
        'property_name': property_obj.square.name,
        'price': price,
        'player_money': game_player.money
      }
    }

  @staticmethod
  @service_result
  @transaction.atomic
  def end_turn(game_id, player_id):
    """End current turn"""
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)

    game_player.has_rolled = False
    game_player.save(update_fields=['has_rolled'])

    next_player = turn_order.advance_turn(game)

    return {
      'success': True,
      'message': f"{next_player.player.user.username}'s turn now"
    }

  @staticmethod
  @service_result
  @transaction.atomic
  def sell_house(game_id, player_id, property_id, number_of_houses):
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_active(game_player)

    try:
      property = Property.objects.select_related('square', 'owner', 'square__color_group').get(id=property_id, game=game)
    except Property.DoesNotExist:
      raise PropertyNotFound('Property not found')

    if property.square and property.square.square_type != SquareType.PROPERTY:
      raise BuildRuleViolation(f"Cannot sell on {property.square.name} (not a property)")

    if number_of_houses < 1 or number_of_houses > 5:
      raise InvalidAction("number_of_houses must be between 1 and 5")

    if property.owner is None or property.owner.id != player.id:
      raise NotPropertyOwner(
        f"Player {player.user.username} does not own {property.square.name}"
      )

    color_group = property.square.color_group
    if color_group is None:
      raise BuildRuleViolation(
        f"{property.square.name} has no color group configured, so build rules cannot be checked"
      )

    if not owns_entire_group(player, color_group, game):
      raise BuildRuleViolation(
        f"Must own all {color_group.name} properties to sell houses on {property.square.name}"
      )

    if property.houses - number_of_houses < 0:
      raise BuildRuleViolation(
        f"Cannot sell {number_of_houses} house(s) from {property.square.name} (current: {property.houses})"
      )

    # Legality before the payout, so an illegal sell reports the rule it
    # breaks rather than the refund it would have received.
    allowed, reason = GameService.can_evenly_sell(
      color_group, game, property, number_of_houses
    )
    if not allowed:
      raise BuildRuleViolation(reason)

    if property.square.house_cost is None:
      # Board misconfiguration, not something the player did. Loud on purpose,
      # but legible rather than a bare TypeError on `None * n`.
      raise ValueError(
        f"Square {property.square.position} ({property.square.name}) has no "
        f"house_cost; re-run `manage.py init_board` to backfill it"
      )

    sale_amount = (property.square.house_cost * number_of_houses) // 2

    game_player.money += sale_amount
    property.houses -= number_of_houses
    game_player.save()
    property.save()

    return {
      'success': True,
      'message': f"Player {player.user.username} sold {number_of_houses} house(s) on property {property.square.name}",
      'data': {
        'property_id': property.id,
        'property_name': property.square.name,
        'houses': property.houses,
        'sale_amount': sale_amount,
        'player_money': game_player.money
      }
    }

  @staticmethod
  @service_result
  @transaction.atomic
  def build_house(game_id, player_id, property_id, number_of_houses):
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_active(game_player)

    try:
      property = Property.objects.select_related('square', 'owner', 'square__color_group').get(id=property_id, game=game)
    except Property.DoesNotExist:
      raise PropertyNotFound('Property not found')

    if property.square and property.square.square_type != SquareType.PROPERTY:
      raise BuildRuleViolation(f"Cannot build on {property.square.name} (not a property)")


    if number_of_houses < 1 or number_of_houses > 5:
      raise InvalidAction("number_of_houses must be between 1 and 5")

    if property.owner is None or property.owner.id != player.id:
      raise NotPropertyOwner(
        f"Player {player.user.username} does not own {property.square.name}"
      )

    color_group = property.square.color_group
    if color_group is None:
      raise BuildRuleViolation(
        f"{property.square.name} has no color group configured, so build rules cannot be checked"
      )

    if not owns_entire_group(player, color_group, game):
      raise BuildRuleViolation(
        f"Must own all {color_group.name} properties to build on {property.square.name}"
      )

    if group_has_mortgage(color_group, game):
      raise BuildRuleViolation(
        f"Cannot build on {property.square.name}: a {color_group.name} property is mortgaged"
      )

    if property.houses + number_of_houses > 5:
      raise BuildRuleViolation(
        f"Cannot have more than 5 houses/1 hotel on {property.square.name} (current: {property.houses})"
      )

    # Legality before affordability, so an illegal build reports the rule it
    # breaks rather than complaining about money.
    allowed, reason = GameService.can_evenly_construct(
      color_group, game, property, number_of_houses
    )
    if not allowed:
      raise BuildRuleViolation(reason)

    if property.square.house_cost is None:
      # Board misconfiguration, not something the player did. Loud on purpose,
      # but legible rather than a bare TypeError on `None * n`.
      raise ValueError(
        f"Square {property.square.position} ({property.square.name}) has no "
        f"house_cost; re-run `manage.py init_board` to backfill it"
      )

    construction_cost = property.square.house_cost * number_of_houses

    if game_player.money < construction_cost:
      raise InsufficientFunds(
        f"Player {player.user.username} does not have ${construction_cost} to make {number_of_houses} houses"
      )

    game_player.money -= construction_cost
    property.houses += number_of_houses
    game_player.save()
    property.save()

    return {
      'success': True,
      'message': f"Player {player.user.username} constructed {number_of_houses} on property {property.square.name}",
      'data': {
        'property_id': property.id,
        'property_name': property.square.name,
        'houses': property.houses,
        'cost': construction_cost,
        'player_money': game_player.money
      }
    }

  @staticmethod
  def _get_own_mortgageable_property(game, player, property_id):
    """
    Look up `property_id` in `game` and check it is a street, railroad or
    utility that `player` owns - the checks mortgaging and unmortgaging share.
    """
    try:
      property = Property.objects.select_related('square', 'owner', 'square__color_group').get(
        id=property_id, game=game
      )
    except Property.DoesNotExist:
      raise PropertyNotFound('Property not found')

    if property.square.square_type not in [
        SquareType.PROPERTY,
        SquareType.RAIL_ROAD,
        SquareType.UTILITY
    ]:
      raise MortgageRuleViolation(f"{property.square.name} cannot be mortgaged")

    if property.owner is None or property.owner.id != player.id:
      raise NotPropertyOwner(
        f"Player {player.user.username} does not own {property.square.name}"
      )

    if property.square.price is None:
      raise MortgageRuleViolation(f"{property.square.name} does not have a valid price")

    return property

  @staticmethod
  @service_result
  @transaction.atomic
  def mortgage_property(game_id, player_id, property_id):
    """
    Mortgage a property to the bank for half its price.

    A mortgaged property collects no rent, and none of its color group may
    have buildings: sell those first.
    """
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_active(game_player)

    property = GameService._get_own_mortgageable_property(game, player, property_id)
    name = property.square.name

    if property.is_mortgaged:
      raise MortgageRuleViolation(f"{name} is already mortgaged")

    color_group = property.square.color_group
    if color_group is not None and group_has_houses(color_group, game):
      raise MortgageRuleViolation(
        f"Sell every building in {color_group.name} before mortgaging {name}"
      )

    payout = mortgage.mortgage_value(property.square.price)
    property.is_mortgaged = True
    property.save(update_fields=['is_mortgaged'])
    bank.transfer(None, game_player, payout)

    return {
      'success': True,
      'message': f"{player.user.username} mortgaged {name} for ${payout}",
      'data': {
        'property_id': property.id,
        'property_name': name,
        'is_mortgaged': True,
        'amount': payout,
        'player_money': game_player.money,
      }
    }

  @staticmethod
  @service_result
  @transaction.atomic
  def unmortgage_property(game_id, player_id, property_id):
    """Lift a mortgage by paying the bank the loan plus 10% interest."""
    game = _get_game(game_id)
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_playing(game)
    preconditions.require_current_player(game, game_player)
    preconditions.require_active(game_player)

    property = GameService._get_own_mortgageable_property(game, player, property_id)
    name = property.square.name

    if not property.is_mortgaged:
      raise MortgageRuleViolation(f"{name} is not mortgaged")

    cost = mortgage.unmortgage_cost(property.square.price)
    if game_player.money < cost:
      raise InsufficientFunds(
        f"Not enough money to unmortgage {name}! Need ${cost}, have ${game_player.money}"
      )

    property.is_mortgaged = False
    property.save(update_fields=['is_mortgaged'])
    bank.transfer(game_player, None, cost)

    return {
      'success': True,
      'message': f"{player.user.username} paid ${cost} to unmortgage {name}",
      'data': {
        'property_id': property.id,
        'property_name': name,
        'is_mortgaged': False,
        'amount': cost,
        'player_money': game_player.money,
      }
    }

  @staticmethod
  def can_evenly_construct(color_group, game, property, number_of_houses):
    """
    Check the even-build rule for adding `number_of_houses` to `property`.

    Returns `(allowed, reason)`.
    """
    if color_group is None:
      return False, 'Property has no color group configured'

    others = other_house_counts(property, color_group, game)

    if not others:
      # A single-property group has nothing to stay even with.
      return True, ''

    lowest = min(others)
    highest_before_last_house = property.houses + number_of_houses - 1

    if highest_before_last_house > lowest:
      headroom = max(0, lowest - property.houses + 1)
      return False, (
        f"Houses must be built evenly across {color_group.name}: "
        f"{property.square.name} has {property.houses} and the lowest in the group "
        f"is {lowest}, so you can add at most {headroom} here"
      )

    return True, ''

  @staticmethod
  def can_evenly_sell(color_group, game, property, number_of_houses):
    """
    Mirror of `can_evenly_construct`: houses must be sold from whichever
    property has the most, so no property falls more than one house behind
    the rest of the group while houses are being sold off.

    Returns `(allowed, reason)`.
    """
    if color_group is None:
      return False, 'Property has no color group configured'

    others = other_house_counts(property, color_group, game)

    if not others:
      # A single-property group has nothing to stay even with.
      return True, ''

    highest = max(others)
    lowest_before_last_house_sold = property.houses - number_of_houses + 1

    if lowest_before_last_house_sold < highest:
      headroom = max(0, property.houses - highest + 1)
      return False, (
        f"Houses must be sold evenly across {color_group.name}: "
        f"{property.square.name} has {property.houses} and the highest in the group "
        f"is {highest}, so you can sell at most {headroom} here"
      )

    return True, ''

  @staticmethod
  @service_result
  @transaction.atomic
  def leave_game(game_id, player_id):
    try:
      game = Game.objects.select_related('created_by').prefetch_related('players').get(id=game_id)
    except Game.DoesNotExist:
      raise GameNotFound('Game not found')
    player = _get_player(player_id)
    game_player = resolve_game_player(game, player)

    preconditions.require_active(game_player)

    if game.state == Game.GameState.FINISHED:
      raise InvalidGameState('Game is already finished')

    if game.state == Game.GameState.PLAYING:
      properties = Property.objects.filter(owner=player, game=game)
      for prop in properties:
        prop.owner = None
        prop.houses = 0
        prop.is_mortgaged = False
        prop.save()

    turn_order.remove_player(game, game_player)
    if game.created_by.id == player_id and game.players.exists():
      new_game_player = game.game_players.filter(is_active=True).first()
      if new_game_player:
        game.created_by = new_game_player.player
        game.save()

    if game.state == Game.GameState.WAITING:
      if game.players.count() == 0:
        Property.objects.filter(game=game).delete()
        game.delete()
        return {
          'success': True,
          'message': f'Game {game.name} was not started and empty and is deleted',
          'game_deleted': True
        }

    game_over = check_game_over(game)
    if game_over:
      winner = game_over['winner']
      message = (
        f'{player.user.username} left the game. {winner} wins!'
        if winner else
        f'{player.user.username} left the game. No players remain.'
      )
      return {
        'success': True,
        'message': message,
        **game_over
      }

    game.save()
    return {
      'success': True,
      'message': f'{player.user.username} left the game',
      'game_id': game.id,
      'player_count': game.players.count(),
      'game_state': game.state
    }
