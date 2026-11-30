from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from game import jail
from game.models import Game, GamePlayer, Property
from game.service import GameService

STATES_AVENUE = 13  # 3 squares past Jail, unowned, no card
CONNECTICUT = 9


class JailReleaseTests(TestCase):
  """
  A jailed player's turn: roll for doubles, pay bail, or use a card, and the
  forced fine on the third failed attempt. Real rolls, scripted dice.
  """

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

  def jail_a(self, jail_turns=0, **fields):
    """Put the first player in jail, ready for their turn."""
    GamePlayer.objects.filter(game=self.game, player=self.players[0]).update(
      is_in_jail=True, position=jail.JAIL_POSITION, jail_turns=jail_turns, **fields
    )

  def gp(self, player):
    return GamePlayer.objects.get(game=self.game, player=player)

  def current_index(self):
    return Game.objects.get(id=self.game.id).current_player_index

  def roll(self, player, die1, die2):
    with patch('game.service.random.randint', side_effect=[die1, die2]):
      return GameService.roll_dice(self.game.id, player.id)

  def other_player_takes_a_turn(self, die1=1, die2=2):
    """Let the second player roll and end their turn, handing play back."""
    b = self.players[1]
    self.assertTrue(self.roll(b, die1, die2)['success'])
    self.assertTrue(GameService.end_turn(self.game.id, b.id)['success'])

  # ---- doubles -----------------------------------------------------------

  def test_doubles_free_the_player_and_move_them_that_roll(self):
    self.start('a', 'b')
    a, _ = self.players
    self.jail_a(jail_turns=1)

    result = self.roll(a, 2, 2)  # 10 + 4 = 14 Virginia Avenue

    self.assertTrue(result['success'])
    self.assertEqual(result['data']['dice']['new_position'], 14)
    self.assertFalse(self.gp(a).is_in_jail)
    self.assertEqual(self.gp(a).position, 14)
    self.assertEqual(self.gp(a).jail_turns, 0)

  def test_doubles_out_of_jail_do_not_earn_another_roll(self):
    self.start('a', 'b')
    a, _ = self.players
    self.jail_a()

    self.roll(a, 3, 3)
    again = self.roll(a, 1, 2)

    self.assertFalse(again['success'])
    self.assertEqual(again['error'], 'InvalidAction')
    self.assertEqual(self.gp(a).doubles_count, 0)
    self.assertTrue(GameService.end_turn(self.game.id, a.id)['success'])

  # ---- failed attempts ---------------------------------------------------

  def test_a_failed_attempt_keeps_the_player_in_jail_and_ends_the_turn(self):
    self.start('a', 'b')
    a, b = self.players
    self.jail_a()

    result = self.roll(a, 1, 2)

    self.assertTrue(result['success'])
    square_result = result['data']['square_result']
    self.assertTrue(square_result['in_jail'])
    self.assertEqual(square_result['jail_turns'], 1)
    self.assertTrue(self.gp(a).is_in_jail)
    self.assertEqual(self.gp(a).position, jail.JAIL_POSITION)
    self.assertEqual(self.gp(a).money, 2000)
    self.assertEqual(self.current_index(), 1)  # it is b's turn

  def test_three_rounds_in_jail_force_the_fine_and_move_on_the_third(self):
    self.start('a', 'b')
    a, b = self.players
    self.jail_a()

    # Attempts 1 and 2: no doubles, stay put, b plays in between.
    for attempt in (1, 2):
      self.roll(a, 1, 2)
      self.assertEqual(self.gp(a).jail_turns, attempt)
      self.assertTrue(self.gp(a).is_in_jail)
      self.other_player_takes_a_turn(*[(1, 2), (2, 1)][attempt - 1])
      self.assertEqual(self.current_index(), 0)

    # Attempt 3: still no doubles, so the $50 is compulsory and a moves 1+2.
    result = self.roll(a, 1, 2)

    self.assertTrue(result['success'])
    self.assertFalse(self.gp(a).is_in_jail)
    self.assertEqual(self.gp(a).jail_turns, 0)
    self.assertEqual(self.gp(a).money, 2000 - jail.BAIL_AMOUNT)
    self.assertEqual(self.gp(a).position, jail.JAIL_POSITION + 3)
    self.assertEqual(result['data']['dice']['new_position'], STATES_AVENUE)

  def test_the_forced_fine_can_bankrupt_a_player(self):
    self.start('a', 'b')
    a, b = self.players
    self.jail_a(jail_turns=2, money=20)

    result = self.roll(a, 1, 2)

    self.assertFalse(result['success'])
    self.assertTrue(result['is_bankrupt'])
    self.assertTrue(result['game_ended'])
    self.assertEqual(result['winner'], 'b')
    self.assertFalse(self.gp(a).is_active)

  def test_bankrupt_by_the_forced_fine_forfeits_properties(self):
    self.start('a', 'b', 'c')
    a, b, c = self.players
    Property.objects.filter(game=self.game, square__position=CONNECTICUT).update(owner=a)
    self.jail_a(jail_turns=2, money=20)

    result = self.roll(a, 1, 2)

    self.assertTrue(result['is_bankrupt'])
    self.assertIsNone(Property.objects.get(game=self.game, square__position=CONNECTICUT).owner)
    self.assertEqual(self.current_index(), 1)

  # ---- paying or using a card still work --------------------------------

  def test_paying_bail_then_rolling_moves_normally_and_doubles_roll_again(self):
    self.start('a', 'b')
    a, _ = self.players
    self.jail_a(jail_turns=2)

    self.assertTrue(GameService.pay_bail(self.game.id, a.id)['success'])
    self.assertEqual(self.gp(a).jail_turns, 0)
    self.assertEqual(self.gp(a).money, 1950)

    first = self.roll(a, 2, 2)  # doubles after paying DO earn another roll: 14
    second = self.roll(a, 1, 3)  # then 18, Tennessee Avenue (not a card square)

    self.assertTrue(first['success'] and second['success'])
    self.assertEqual(self.gp(a).position, 18)

  def test_using_a_card_resets_the_attempt_count(self):
    self.start('a', 'b')
    a, _ = self.players
    self.jail_a(jail_turns=2, get_out_of_jail_cards=1)

    self.assertTrue(GameService.use_jail_card(self.game.id, a.id)['success'])

    self.assertFalse(self.gp(a).is_in_jail)
    self.assertEqual(self.gp(a).jail_turns, 0)
    self.assertEqual(self.gp(a).get_out_of_jail_cards, 0)

  # ---- going to jail starts the count again ------------------------------

  def test_going_to_jail_restarts_the_attempt_count(self):
    self.start('a', 'b')
    a, _ = self.players
    GamePlayer.objects.filter(game=self.game, player=a).update(jail_turns=2, position=3)

    jail.send_to_jail(self.gp(a))

    self.assertTrue(self.gp(a).is_in_jail)
    self.assertEqual(self.gp(a).jail_turns, 0)

  def test_a_player_not_in_jail_is_unaffected(self):
    self.start('a', 'b')
    a, _ = self.players

    result = self.roll(a, 1, 2)

    self.assertTrue(result['success'])
    self.assertEqual(self.gp(a).position, 3)
    self.assertEqual(self.gp(a).jail_turns, 0)
