from django.db import models
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator, MaxValueValidator
from game.enums import SquareType

class Player(models.Model):
  id: int
  user = models.OneToOneField(
      User,
      on_delete=models.PROTECT,
      related_name='monopoly_player'
  )
  created_at = models.DateTimeField(auto_now_add=True)
  updated_at = models.DateTimeField(auto_now=True)

class Game(models.Model):
  id: int
  class GameState(models.TextChoices):
    WAITING = 'WT', 'Waiting for Players'
    PLAYING = 'PL', 'Playing'
    FINISHED = 'FI', 'Finished'
    CANCELLED = 'CA', 'Cancelled'

  name = models.CharField(max_length=100, default="Monopoly Game")
  players = models.ManyToManyField(
    Player,
    through='GamePlayer',
    related_name="games",
    verbose_name="list of players"
  )
  max_players = models.IntegerField(
      default=4,
      validators=[MinValueValidator(2), MaxValueValidator(8)]
  )
  min_players = models.IntegerField(
      default=2,
      validators=[MinValueValidator(2), MaxValueValidator(4)]
  )
  state = models.CharField(max_length=2, choices=GameState.choices,
        default=GameState.WAITING)
  current_player_index = models.IntegerField(default=0)
  turn_number = models.IntegerField(default=0)
  created_at = models.DateTimeField(auto_now_add=True)
  updated_at = models.DateTimeField(auto_now=True)
  created_by = models.ForeignKey(Player,  on_delete=models.PROTECT, related_name='created_games',         null=False,  # Allow null temporarily
        blank=True)  # Allow blank in forms)

  def can_join(self, player):
    """Check if a player can join this game"""
    if self.state != self.GameState.WAITING:
        return False, "Game already started or finished"
    if self.players.count() >= self.max_players:
        return False, "Game is full"
    if self.players.filter(id=player.id).exists():
        return False, "Already in this game"
    return True, "Can join"

  def can_start(self):
    if self.state != self.GameState.WAITING:
        return False, "Game already started or finished"

    if self.players.count() < self.min_players:
       return False, f"Need {self.min_players} players to start game"

    return True, "Can start"

  def start_game(self):
    self.state = self.GameState.PLAYING
    self.current_player_index = 0
    self.turn_number = 0
    self.save()

    return self

class GamePlayer(models.Model):
  game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='game_players')
  player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name='game_players')
  money = models.IntegerField(default=2000)
  position = models.IntegerField(default=0)
  is_in_jail = models.BooleanField(default=False)
  jail_turns = models.IntegerField(default=0)
  get_out_of_jail_cards = models.IntegerField(default=0)
  doubles_count = models.IntegerField(default=0)
  has_rolled = models.BooleanField(default=False)
  is_active = models.BooleanField(default=True)
  # A debt the player cannot pay from cash but could raise by selling houses
  # and mortgaging. 0 means no debt. `debt_creditor` is who is owed; None
  # means the bank.
  debt_amount = models.IntegerField(default=0)
  debt_creditor = models.ForeignKey(
    'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='debts_owed_to'
  )
  joined_at = models.DateTimeField(auto_now_add=True)

  class Meta:
    unique_together = ('game', 'player')
    ordering = ['id']

  def __str__(self):
    return f"{self.player.user.username} in {self.game.name}"

class ColorGroup(models.Model):
   name = models.CharField(max_length=50)
   color_code = models.CharField(max_length=7, help_text="Hex color code")

class Square(models.Model):
  position = models.IntegerField(unique=True, validators=[MinValueValidator(0), MaxValueValidator(39)])
  name = models.CharField(max_length=100)
  square_type = models.CharField(max_length=2, choices=SquareType.choices)
  color_group = models.ForeignKey(ColorGroup, on_delete=models.SET_NULL, null=True, blank=True)
  price = models.IntegerField(null=True, blank=True)
  rent = models.IntegerField(null=True, blank=True)
  tax_amount = models.IntegerField(null=True, blank=True)
  house_cost = models.IntegerField(null=True, blank=True)

  def __str__(self):
     return f"{self.position}: {self.name}"

class Property(models.Model):
  id: int
  square = models.ForeignKey(Square, on_delete = models.CASCADE, related_name='property')
  owner = models.ForeignKey('Player', on_delete=models.SET_NULL, null=True, blank=True, related_name='properties')
  houses = models.IntegerField(default=0, validators=[MinValueValidator(0), MaxValueValidator(5)])
  is_mortgaged = models.BooleanField(default=False)
  game = models.ForeignKey('Game', on_delete=models.SET_NULL, related_name='properties', null=True)

  class Meta:
     unique_together = ('square', 'game')
     
  def __str__(self):
    return f"{self.square.name} - {self.owner.user.username if self.owner else 'Unowned'}"

  def set_owner(self, player):
    """Safely set the owner"""
    self.owner = player
    self.save()
    return self