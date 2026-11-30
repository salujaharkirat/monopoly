import random
from abc import ABC, abstractmethod

from game import bank, bankruptcy, jail
from game.game_player import resolve as resolve_game_player
from game.rent_calculator import RentCalculator
from game.models import GamePlayer, Square, Game, Property

from django.db.models import Sum

from game.constants import CHANCE_CARDS, COMMUNITY_CHEST_CARDS
from game.strategies.card_strategy import CardStrategyFactory
from game.enums import CardType, SquareType

# One Get Out of Jail Free card lives in each deck.
JAIL_CARDS_IN_PLAY = sum(
  1 for card in CHANCE_CARDS + COMMUNITY_CHEST_CARDS
  if card.get('type') == CardType.GET_OUT_OF_JAIL
)


class SquareStrategy(ABC):
  """
  Applies the effect of landing on one kind of square.

  `dice_roll` is the total the player just rolled. Utility rent is a multiple
  of it, so it has to travel all the way down from `roll_dice`.

  `bank_module`/`bankruptcy_module` are injected (defaulting to the real
  `bank`/`bankruptcy` modules) so a subclass that moves money can be
  unit-tested against a fake ledger - asserting on the message/branching a
  bankruptcy outcome produces - without needing to actually drain a
  `GamePlayer`'s money to exactly zero to exercise that branch.
  """

  def __init__(self, bank_module=bank, bankruptcy_module=bankruptcy):
    self._bank = bank_module
    self._bankruptcy = bankruptcy_module

  @abstractmethod
  def execute(self, game_player: GamePlayer, square: Square, game: Game, dice_roll: int = 0):
    ...


class NoOpSquareStrategy(SquareStrategy):
  """For squares that do nothing on landing (Free Parking, Just Visiting)."""

  def __init__(self, message):
    self._message = message

  def execute(self, game_player: GamePlayer, square: Square, game: Game, dice_roll: int = 0):
    return {'message': self._message}


class GoSquareStrategy(SquareStrategy):
  def execute(self, game_player: GamePlayer, square: Square, game: Game, dice_roll: int = 0):
    return {
      'message': f"{game_player.player.user.username} landed on GO"
    }


class PropertySquareStrategy(SquareStrategy):
  """Handles properties, railroads and utilities - anything ownable."""

  def execute(self, game_player: GamePlayer, square: Square, game: Game, dice_roll: int = 0):
    property = Property.objects.select_related('square', 'owner').get(
      square=square, game=game
    )

    if not property.owner:
      return {
        'message': f"{square.name} available for ${square.price}",
        'can_buy': True,
        'price': square.price,
        'property_id': property.id,
      }

    if property.owner.id == game_player.player.id:
      return {
        'message': f"You already own {square.name}"
      }

    if property.is_mortgaged:
      return {
        'message': f"{square.name} is mortgaged - no rent due"
      }

    rent = RentCalculator.calculate_rent(game, property, dice_roll)
    owner_game_player = resolve_game_player(game, property.owner)

    result = self._bankruptcy.settle_debt(game_player, owner_game_player, rent)

    if result['is_bankrupt']:
      return {
        'is_bankrupt': True,
        'message': f"Went bankrupt while paying ${rent} paid ${result['paid_amount']}"
      }

    if result.get('pending'):
      return {
        'message': f"Owes ${rent} rent to {property.owner.user.username} - raise the cash to pay",
        'debt_pending': True,
        'amount_owed': rent,
      }

    return {
      'message': f"Paid ${result['paid_amount']} rent to {property.owner.user.username}",
      'rent_paid': rent,
    }


class TaxSquareStrategy(SquareStrategy):
  def execute(self, game_player: GamePlayer, square: Square, game: Game, dice_roll: int = 0):
    # Bankruptcy impact
    tax_amount = square.tax_amount or 100
    result = self._bankruptcy.settle_debt(game_player, None, tax_amount)

    if result['is_bankrupt']:
      return {
        'message': f"Went bankrupt while paying ${tax_amount} paid ${result['paid_amount']}",
        'amount': result['paid_amount'],
        'is_bankrupt': result['is_bankrupt']
      }

    if result.get('pending'):
      return {
        'message': f"Owes ${tax_amount} in taxes - raise the cash to pay",
        'debt_pending': True,
        'amount_owed': tax_amount,
        'is_bankrupt': False,
      }

    return {
      'message': f"Paid ${result['paid_amount']} in taxes",
      'amount': tax_amount,
      'is_bankrupt': result['is_bankrupt']
    }


class GoToJailSquareStrategy(SquareStrategy):
  def execute(self, game_player: GamePlayer, square: Square, game: Game, dice_roll: int = 0):
    jail.send_to_jail(game_player)
    return {
      'message': 'Go to Jail!',
      'new_position': jail.JAIL_POSITION,
    }


class CardSquareStrategy(SquareStrategy):
  """
  Draws from a deck and delegates to the matching card strategy.

  Chance and Community Chest differ only by deck and label, so they share this
  one implementation.
  """

  def __init__(self, deck, deck_name, label):
    self._deck = deck
    self._deck_name = deck_name
    self._label = label

  def draw(self, game=None):
    """
    Pick the next card.

    A held Get Out of Jail Free card is out of its deck until it is used, so
    once every one of them is held (`JAIL_CARDS_IN_PLAY`) the card cannot be
    drawn again. Only active players count: a bankrupt player's cards are
    back in the decks.

    Which deck a held card came from is not recorded, so with one held the
    jail card stays drawable from both decks. The cap on the total is exact.
    """
    deck = self._deck
    if game is not None and self._jail_cards_held(game) >= JAIL_CARDS_IN_PLAY:
      deck = [card for card in deck if card.get('type') != CardType.GET_OUT_OF_JAIL]
    return random.choice(deck)

  @staticmethod
  def _jail_cards_held(game):
    held = GamePlayer.objects.filter(game=game, is_active=True).aggregate(
      total=Sum('get_out_of_jail_cards')
    )['total']
    return held or 0

  def execute(self, game_player: GamePlayer, square: Square, game: Game, dice_roll: int = 0):
    card = self.draw(game)
    strategy = CardStrategyFactory.get_strategy(card.get('type'))
    outcome = strategy.execute(game_player, square, game, card)

    card_name = card.get('name', 'Card')
    description = card.get('description', '')

    message = f"{self._label}: {card_name} - {description}"
    amount = outcome.get('amount') or 0
    if amount:
      message += f" (${amount})"

    return {
      **outcome,
      'message': message,
      'card_name': card_name,
      'description': description,
      # Clients read the card definition and the outcome from this single
      # object, so they are merged with the outcome winning.
      'card': {
        **card,
        **outcome,
        'deck': self._deck_name,
        'card_name': card_name,
        'description': description,
      },
    }


class SquareStrategyFactory:
  _strategies = {
    SquareType.GO: GoSquareStrategy(),
    SquareType.PROPERTY: PropertySquareStrategy(),
    SquareType.RAIL_ROAD: PropertySquareStrategy(),
    SquareType.UTILITY: PropertySquareStrategy(),
    SquareType.TAX: TaxSquareStrategy(),
    SquareType.GO_TO_JAIL: GoToJailSquareStrategy(),
    SquareType.JAIL: NoOpSquareStrategy('Just visiting jail'),
    SquareType.FREE_PARKING: NoOpSquareStrategy('Free parking - nothing happens'),
    SquareType.CHANCE: CardSquareStrategy(CHANCE_CARDS, 'chance', 'Chance'),
    SquareType.COMMUNITY_CHEST: CardSquareStrategy(
      COMMUNITY_CHEST_CARDS, 'community_chest', 'Community Chest'
    ),
  }

  @classmethod
  def get_strategy(cls, square_type):
    strategy = cls._strategies.get(square_type)
    if strategy is None:
      # A missing strategy is a programming error, not a rule violation, so it
      # must not be a GameError.
      raise ValueError(f"No square strategy registered for {square_type!r}")

    return strategy
