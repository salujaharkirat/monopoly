import asyncio
import json
from unittest.mock import patch

from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from rest_framework.authtoken.models import Token

from game.mortgage import mortgage_value, unmortgage_cost
from game.models import Game, GamePlayer, Property
from game.routing import websocket_urlpatterns
from game.service import GameService

GO = 0
MEDITERRANEAN = 1
BALTIC = 3
READING_RAILROAD = 5
CONNECTICUT = 9
ELECTRIC_COMPANY = 12


class MortgageValueTests(SimpleTestCase):
  def test_the_bank_pays_half_the_price(self):
    self.assertEqual(mortgage_value(60), 30)
    self.assertEqual(mortgage_value(350), 175)
    self.assertEqual(mortgage_value(400), 200)

  def test_unmortgaging_costs_the_loan_plus_ten_percent(self):
    self.assertEqual(unmortgage_cost(60), 33)
    self.assertEqual(unmortgage_cost(200), 110)
    self.assertEqual(unmortgage_cost(400), 220)

  def test_interest_rounds_up_to_a_whole_dollar(self):
    # $150 -> $75 loan, $7.50 interest -> $83
    self.assertEqual(unmortgage_cost(150), 83)
    # $350 -> $175 loan, $17.50 interest -> $193
    self.assertEqual(unmortgage_cost(350), 193)


class GameCase(TestCase):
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

  def prop(self, position):
    return Property.objects.get(game=self.game, square__position=position)

  def own(self, player, *positions, houses=0, mortgaged=False):
    Property.objects.filter(game=self.game, square__position__in=positions).update(
      owner=player, houses=houses, is_mortgaged=mortgaged
    )

  def mortgage(self, player, position):
    return GameService.mortgage_property(self.game.id, player.id, self.prop(position).id)

  def unmortgage(self, player, position):
    return GameService.unmortgage_property(self.game.id, player.id, self.prop(position).id)

  def roll(self, player, die1, die2):
    with patch('game.service.random.randint', side_effect=[die1, die2]):
      return GameService.roll_dice(self.game.id, player.id)

  def assert_refused(self, result, error):
    self.assertFalse(result['success'], result)
    self.assertEqual(result['error'], error)


class MortgageTests(GameCase):
  def test_mortgaging_pays_half_the_price(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, CONNECTICUT)  # $120

    result = self.mortgage(a, CONNECTICUT)

    self.assertTrue(result['success'], result)
    self.assertEqual(result['data']['amount'], 60)
    self.assertTrue(self.prop(CONNECTICUT).is_mortgaged)
    self.assertEqual(self.gp(a).money, 2060)

  def test_railroads_and_utilities_can_be_mortgaged_too(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, READING_RAILROAD, ELECTRIC_COMPANY)

    self.assertEqual(self.mortgage(a, READING_RAILROAD)['data']['amount'], 100)
    self.assertEqual(self.mortgage(a, ELECTRIC_COMPANY)['data']['amount'], 75)
    self.assertEqual(self.gp(a).money, 2175)

  def test_a_mortgaged_property_collects_no_rent(self):
    self.start('a', 'b')
    a, b = self.players
    self.own(a, CONNECTICUT)
    self.assertTrue(self.mortgage(a, CONNECTICUT)['success'])
    GameService.end_turn(self.game.id, a.id)

    result = self.roll(b, 4, 5)  # 0 -> 9 Connecticut Avenue

    self.assertIn('mortgaged', result['data']['square_result']['message'])
    self.assertEqual(self.gp(b).money, 2000)
    self.assertEqual(self.gp(a).money, 2060)

  def test_cannot_mortgage_someone_elses_property(self):
    self.start('a', 'b')
    a, b = self.players
    self.own(b, CONNECTICUT)
    self.assert_refused(self.mortgage(a, CONNECTICUT), 'NotPropertyOwner')

  def test_cannot_mortgage_an_unowned_property(self):
    self.start('a', 'b')
    self.assert_refused(self.mortgage(self.players[0], CONNECTICUT), 'NotPropertyOwner')

  def test_cannot_mortgage_a_square_that_is_not_ownable(self):
    self.start('a', 'b')
    self.assert_refused(self.mortgage(self.players[0], GO), 'MortgageRuleViolation')

  def test_cannot_mortgage_twice(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, CONNECTICUT)
    self.mortgage(a, CONNECTICUT)

    self.assert_refused(self.mortgage(a, CONNECTICUT), 'MortgageRuleViolation')
    self.assertEqual(self.gp(a).money, 2060)

  def test_cannot_mortgage_out_of_turn(self):
    self.start('a', 'b')
    _, b = self.players
    self.own(b, CONNECTICUT)
    self.assert_refused(self.mortgage(b, CONNECTICUT), 'NotYourTurn')

  def test_cannot_mortgage_while_the_group_has_buildings(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, MEDITERRANEAN, BALTIC, houses=1)

    # Not even a property that has no building itself.
    self.own(a, MEDITERRANEAN, houses=0)
    self.assert_refused(self.mortgage(a, MEDITERRANEAN), 'MortgageRuleViolation')

    # Sell the last building and it is allowed.
    sold = GameService.sell_house(self.game.id, a.id, self.prop(BALTIC).id, 1)
    self.assertTrue(sold['success'], sold)
    self.assertTrue(self.mortgage(a, MEDITERRANEAN)['success'])

  def test_cannot_build_while_a_property_in_the_group_is_mortgaged(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, MEDITERRANEAN, BALTIC)
    self.assertTrue(self.mortgage(a, MEDITERRANEAN)['success'])

    blocked = GameService.build_house(self.game.id, a.id, self.prop(BALTIC).id, 1)
    self.assert_refused(blocked, 'BuildRuleViolation')

    self.assertTrue(self.unmortgage(a, MEDITERRANEAN)['success'])
    allowed = GameService.build_house(self.game.id, a.id, self.prop(BALTIC).id, 1)
    self.assertTrue(allowed['success'], allowed)


class UnmortgageTests(GameCase):
  def test_unmortgaging_costs_the_loan_plus_interest(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, CONNECTICUT, mortgaged=True)  # $120 -> $60 loan -> $66

    result = self.unmortgage(a, CONNECTICUT)

    self.assertTrue(result['success'], result)
    self.assertEqual(result['data']['amount'], 66)
    self.assertFalse(self.prop(CONNECTICUT).is_mortgaged)
    self.assertEqual(self.gp(a).money, 2000 - 66)

  def test_a_round_trip_costs_the_interest(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, ELECTRIC_COMPANY)

    self.mortgage(a, ELECTRIC_COMPANY)   # +75
    self.unmortgage(a, ELECTRIC_COMPANY)  # -83

    self.assertEqual(self.gp(a).money, 2000 - 8)

  def test_unmortgaged_property_collects_rent_again(self):
    self.start('a', 'b')
    a, b = self.players
    self.own(a, CONNECTICUT, mortgaged=True)
    self.unmortgage(a, CONNECTICUT)
    GameService.end_turn(self.game.id, a.id)

    result = self.roll(b, 4, 5)

    self.assertEqual(result['data']['square_result']['rent_paid'], 8)

  def test_cannot_unmortgage_without_the_money(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, CONNECTICUT, mortgaged=True)
    GamePlayer.objects.filter(game=self.game, player=a).update(money=65)

    self.assert_refused(self.unmortgage(a, CONNECTICUT), 'InsufficientFunds')
    self.assertTrue(self.prop(CONNECTICUT).is_mortgaged)
    self.assertEqual(self.gp(a).money, 65)

  def test_cannot_unmortgage_a_property_that_is_not_mortgaged(self):
    self.start('a', 'b')
    a, _ = self.players
    self.own(a, CONNECTICUT)
    self.assert_refused(self.unmortgage(a, CONNECTICUT), 'MortgageRuleViolation')

  def test_cannot_unmortgage_someone_elses_property(self):
    self.start('a', 'b')
    a, b = self.players
    self.own(b, CONNECTICUT, mortgaged=True)
    self.assert_refused(self.unmortgage(a, CONNECTICUT), 'NotPropertyOwner')


class MortgageWebSocketTests(TransactionTestCase):
  """The actions and events a client sees, including sell_house's house_sold."""

  def test_mortgage_and_sale_events_reach_the_client(self):
    call_command('init_board', verbosity=0)
    users = [User.objects.create_user(n, password='pw') for n in ('wa', 'wb')]
    a, b = [u.monopoly_player for u in users]
    game = Game.objects.create(created_by=a, max_players=4)
    for player in (a, b):
      GamePlayer.objects.create(game=game, player=player)
    GameService.start_game(game.id, a.id)
    Property.objects.filter(game=game, square__position__in=[MEDITERRANEAN, BALTIC]).update(
      owner=a, houses=1
    )
    ids = {p.square.position: p.id for p in Property.objects.filter(game=game).select_related('square')}
    token = Token.objects.create(user=users[0]).key
    token_b = Token.objects.create(user=users[1]).key
    app = URLRouter(websocket_urlpatterns)

    async def exchange(client, **message):
      await client.send_to(text_data=json.dumps(message))
      return json.loads(await client.receive_from(timeout=3))

    async def play():
      client = WebsocketCommunicator(app, f'/ws/game/{game.id}/?token={token}')
      await client.connect()
      await client.receive_from()  # initial game_state

      sold_1 = await exchange(client, action='sell_house', property_id=ids[MEDITERRANEAN], number_of_houses=1)
      sold_2 = await exchange(client, action='sell_house', property_id=ids[BALTIC], number_of_houses=1)
      mortgaged = await exchange(client, action='mortgage_property', property_id=ids[MEDITERRANEAN])
      refused = await exchange(client, action='mortgage_property', property_id=ids[MEDITERRANEAN])
      unmortgaged = await exchange(client, action='unmortgage_property', property_id=ids[MEDITERRANEAN])
      await client.disconnect()

      other = WebsocketCommunicator(app, f'/ws/game/{game.id}/?token={token_b}')
      await other.connect()
      await other.receive_from()
      out_of_turn = await exchange(other, action='mortgage_property', property_id=ids[BALTIC])
      await other.disconnect()
      return sold_1, sold_2, mortgaged, refused, unmortgaged, out_of_turn

    sold_1, sold_2, mortgaged, refused, unmortgaged, out_of_turn = asyncio.run(play())

    self.assertEqual(sold_1['type'], 'house_sold')
    self.assertEqual(sold_2['type'], 'house_sold')
    self.assertEqual(mortgaged['type'], 'property_mortgaged')
    self.assertTrue(mortgaged['data']['mortgage_data']['is_mortgaged'])
    self.assertEqual(refused['type'], 'error')
    self.assertIn('already mortgaged', refused['message'])
    self.assertEqual(unmortgaged['type'], 'property_unmortgaged')
    self.assertFalse(unmortgaged['data']['mortgage_data']['is_mortgaged'])
    self.assertEqual(out_of_turn, {'type': 'error', 'message': 'Not your turn'})
