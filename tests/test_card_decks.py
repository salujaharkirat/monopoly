from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from game.constants import CHANCE_CARDS, COMMUNITY_CHEST_CARDS
from game.enums import CardType
from game.models import Game, GamePlayer, Property
from game.service import GameService
from game.strategies.square_strategy import CardSquareStrategy, SquareStrategyFactory

CHANCE_SQUARE = 7
GO_BACK_3 = next(c for c in CHANCE_CARDS if c['type'] == CardType.MOVE_BACK)
COLLECT_50 = {'type': CardType.COLLECT_MONEY, 'name': 'Prize', 'description': 'x', 'amount': 50}
INCOME_TAX = 4
NEW_YORK = 19
COMMUNITY_CHEST_33 = 33


class DeckTestCase(TestCase):
  @classmethod
  def setUpTestData(cls):
    call_command('init_board', verbosity=0)

  def start(self, *names):
    users = [User.objects.create_user(n, password='pw') for n in names]
    self.players = [u.monopoly_player for u in users]
    self.game = Game.objects.create(created_by=self.players[0], max_players=4)
    for player in self.players:
      GamePlayer.objects.create(game=self.game, player=player)
    self.assertTrue(GameService.start_game(self.game.id, self.players[0].id)['success'])

  def gp(self, player):
    return GamePlayer.objects.get(game=self.game, player=player)

  def update(self, player, **fields):
    GamePlayer.objects.filter(game=self.game, player=player).update(**fields)

  def roll(self, player, die1, die2):
    with patch('game.service.random.randint', side_effect=[die1, die2]):
      return GameService.roll_dice(self.game.id, player.id)


class GoBackThreeSpacesTests(DeckTestCase):
  """Chance sits at 7, 22 and 36; three back is Income Tax, New York Ave, Community Chest."""

  def land_on_chance_and_draw(self, player, die1, die2, *cards):
    with patch.object(CardSquareStrategy, 'draw', side_effect=list(cards)):
      return self.roll(player, die1, die2)

  def test_landing_on_income_tax_pays_the_tax(self):
    self.start('a', 'b')
    a, _ = self.players

    result = self.land_on_chance_and_draw(a, 3, 4, GO_BACK_3)  # 0 -> Chance (7) -> 4

    self.assertTrue(result['success'])
    self.assertEqual(self.gp(a).position, INCOME_TAX)
    self.assertEqual(self.gp(a).money, 1800)
    self.assertEqual(result['data']['square_result']['new_position'], INCOME_TAX)

  def test_going_bankrupt_on_that_tax_ends_the_game(self):
    self.start('a', 'b')
    a, _ = self.players
    self.update(a, money=100)

    result = self.land_on_chance_and_draw(a, 3, 4, GO_BACK_3)

    self.assertTrue(result['is_bankrupt'])
    self.assertTrue(result['game_ended'])
    self.assertEqual(result['winner'], 'b')

  def test_landing_on_an_owned_property_pays_rent(self):
    self.start('a', 'b')
    a, b = self.players
    Property.objects.filter(game=self.game, square__position=NEW_YORK).update(owner=b)
    self.update(a, position=15)

    result = self.land_on_chance_and_draw(a, 3, 4, GO_BACK_3)  # 15 + 7 = 22 Chance -> 19

    self.assertEqual(self.gp(a).position, NEW_YORK)
    self.assertEqual(self.gp(a).money, 2000 - 16)
    self.assertEqual(self.gp(b).money, 2000 + 16)
    self.assertEqual(result['data']['square_result']['rent_paid'], 16)

  def test_landing_on_an_unowned_property_offers_it_for_sale(self):
    self.start('a', 'b')
    a, _ = self.players
    self.update(a, position=15)

    result = self.land_on_chance_and_draw(a, 3, 4, GO_BACK_3)

    square_result = result['data']['square_result']
    self.assertTrue(square_result['can_buy'])
    self.assertEqual(square_result['property_id'], Property.objects.get(
      game=self.game, square__position=NEW_YORK).id)

  def test_landing_on_community_chest_draws_another_card(self):
    self.start('a', 'b')
    a, _ = self.players
    self.update(a, position=29)

    # 29 + 7 = 36 Chance -> back to 33 Community Chest -> second card pays $50
    self.land_on_chance_and_draw(a, 3, 4, GO_BACK_3, COLLECT_50)

    self.assertEqual(self.gp(a).position, COMMUNITY_CHEST_33)
    self.assertEqual(self.gp(a).money, 2050)

  def test_moving_back_never_collects_go_money(self):
    self.start('a', 'b')
    a, _ = self.players

    self.land_on_chance_and_draw(a, 3, 4, GO_BACK_3)

    # Only the tax: no $200 either way.
    self.assertEqual(self.gp(a).money, 2000 - 200)


class JailCardSupplyTests(DeckTestCase):
  """Each deck holds one Get Out of Jail Free card, and a held card is not in its deck."""

  def deck_offered(self, strategy, game):
    """The cards `draw` chooses from."""
    offered = []
    with patch('game.strategies.square_strategy.random.choice', side_effect=lambda deck: offered.append(deck) or deck[0]):
      strategy.draw(game)
    return offered[0]

  def has_jail_card(self, deck):
    return any(card['type'] == CardType.GET_OUT_OF_JAIL for card in deck)

  def strategies(self):
    return (
      SquareStrategyFactory.get_strategy('CH'),
      SquareStrategyFactory.get_strategy('CC'),
    )

  def test_jail_cards_are_drawable_while_none_are_held(self):
    self.start('a', 'b')
    for strategy in self.strategies():
      self.assertTrue(self.has_jail_card(self.deck_offered(strategy, self.game)))

  def test_jail_cards_are_drawable_while_one_is_held(self):
    self.start('a', 'b')
    self.update(self.players[0], get_out_of_jail_cards=1)
    for strategy in self.strategies():
      self.assertTrue(self.has_jail_card(self.deck_offered(strategy, self.game)))

  def test_no_jail_card_can_be_drawn_once_every_card_is_held(self):
    self.start('a', 'b')
    a, b = self.players
    self.update(a, get_out_of_jail_cards=1)
    self.update(b, get_out_of_jail_cards=1)
    for strategy in self.strategies():
      self.assertFalse(self.has_jail_card(self.deck_offered(strategy, self.game)))

  def test_one_player_holding_both_also_exhausts_the_supply(self):
    self.start('a', 'b')
    self.update(self.players[0], get_out_of_jail_cards=2)
    for strategy in self.strategies():
      self.assertFalse(self.has_jail_card(self.deck_offered(strategy, self.game)))

  def test_a_bankrupt_players_cards_go_back_in_the_deck(self):
    self.start('a', 'b', 'c')
    a, b, c = self.players
    self.update(a, get_out_of_jail_cards=2, is_active=False)
    for strategy in self.strategies():
      self.assertTrue(self.has_jail_card(self.deck_offered(strategy, self.game)))

  def test_other_cards_are_still_drawable_when_supply_is_exhausted(self):
    self.start('a', 'b')
    self.update(self.players[0], get_out_of_jail_cards=2)
    chance, community = self.strategies()
    self.assertEqual(
      len(self.deck_offered(chance, self.game)),
      len(CHANCE_CARDS) - 1,
    )
    self.assertEqual(
      len(self.deck_offered(community, self.game)),
      len(COMMUNITY_CHEST_CARDS) - 1,
    )

  def test_a_player_can_no_longer_hoard_jail_cards(self):
    self.start('a', 'b')
    a, _ = self.players
    square = Property.objects.get(game=self.game, square__position=CHANCE_SQUARE).square

    for _ in range(300):
      # Random cards can cost money or send a player to jail; keep the player
      # solvent and active so only the jail-card supply is being measured.
      self.update(a, money=10**7, is_in_jail=False, is_active=True)
      GameService.handle_square_landing(self.gp(a), square, self.game, 7)

    self.assertLessEqual(self.gp(a).get_out_of_jail_cards, 2)
