# Monopoly

[![Django CI](https://github.com/salujaharkirat/monopoly/actions/workflows/django.yml/badge.svg)](https://github.com/salujaharkirat/monopoly/actions/workflows/django.yml)

## **Project Overview**

A real-time multiplayer Monopoly game, driven entirely by its backend. There is no UI: every action is a REST call or a WebSocket message, and any client (curl, a script, a bot, a test) can play.

**Rules implemented:** dice and doubles, Pass GO, buying and rent (streets scale with houses, railroads and utilities with how many you own), houses and hotels, mortgaging, Chance and Community Chest, taxes, jail (bail, Get Out of Jail Free cards, three-turn limit), bankruptcy and a winner.

**Not implemented:** trading, auctions, selling assets to cover a debt (a player who cannot pay in cash goes bankrupt), the 32-house / 12-hotel supply limit, and a shuffled card deck (cards are drawn at random).

---

## **Tech Stack**

- **Backend:** Django, DRF, Channels, Daphne
- **Database:** MySQL (see `config/settings.py`)
- **Channel layer:** in-memory (dev), Redis (prod)

---

## **API**

All endpoints except login/register require `Authorization: Token <key>`.

### REST

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/auth/register/` | Create an account |
| POST | `/api/auth/login/` | Get a token |
| POST | `/api/auth/logout/` | Invalidate the token |
| GET | `/api/auth/me/` | Current user |
| GET | `/api/user/profile/` | Player profile |
| GET | `/api/games/` | Your games |
| POST | `/api/games/create/` | Create a game |
| GET | `/api/games/<id>/` | Game details |
| POST | `/api/games/<id>/join/` | Join a game |
| POST | `/api/games/<id>/start/` | Start a game |

### WebSocket

Connect to `ws://<host>/ws/game/<game_id>/?token=<key>`.

Send JSON `{"action": "<name>", ...}`. Actions: `roll_dice`, `start_game`, `end_turn`, `buy_property`, `game_state`, `build_house`, `sell_house`, `mortgage_property`, `unmortgage_property`, `pay_bail`, `use_jail_card`, `leave_game`.

The server sends `{"type": "<event>", "data": ...}`. Events: `game_state`, `game_started`, `game_update`, `dice_rolled`, `property_purchased`, `house_built`, `house_sold`, `property_mortgaged`, `property_unmortgaged`, `turn_ended`, `bail_paid`, `jail_card_used`, `game_left`, and `error` (with `message`).

On connect you immediately receive a `game_state` message. Results are broadcast to everyone connected to the game, except `game_state` (sent only to the requester) and `error` (sent only to the player whose action was refused).

#### Actions

| Action | Extra fields | Success event |
| --- | --- | --- |
| `start_game` | none | `game_started` |
| `roll_dice` | none | `dice_rolled` |
| `buy_property` | `property_id` | `property_purchased` |
| `end_turn` | none | `turn_ended` |
| `build_house` | `property_id`, `number_of_houses` (1-5) | `house_built` |
| `sell_house` | `property_id`, `number_of_houses` (1-5) | `house_sold` |
| `mortgage_property` | `property_id` | `property_mortgaged` |
| `unmortgage_property` | `property_id` | `property_unmortgaged` |
| `pay_bail` | none | `bail_paid` |
| `use_jail_card` | none | `jail_card_used` |
| `leave_game` | none | `game_left` |
| `game_state` | none | `game_state` |

`property_id` is the `Property` row id, not the board position. Every game state has a `properties` list (`id`, `square`, `owner`, `houses`, `is_mortgaged`) and a `squares` list, and `square` links a property to its board square.

#### Event payloads

`dice_rolled` carries the roll, what the landing did, and the new state:

```json
{
  "type": "dice_rolled",
  "data": {
    "dice": {"dice1": 3, "dice2": 4, "is_doubles": false, "old_position": 0,
             "new_position": 7, "passed_go": false, "total": 7},
    "square_result": {"message": "...", "can_buy": true, "property_id": 12},
    "game_state": {"...": "..."}
  }
}
```

`square_result` depends on the square: `can_buy` and `property_id` for an unowned property, `rent_paid` for an owned one, `amount` for a tax, `new_position` after a card moves you, `in_jail` and `jail_turns` for a failed jail roll, `sent_to_jail` for Go to Jail.

`property_purchased`, `house_built`, `house_sold`, `property_mortgaged`, `property_unmortgaged`, `bail_paid` and `turn_ended` share one shape: a `message`, a result object (`purchase_data`, `build_data`, `sale_data`, `mortgage_data`, `bail_data`) where the action has one, and the full `game_state`:

```json
{"type": "property_mortgaged",
 "data": {"message": "...", "mortgage_data": {"amount": 60, "is_mortgaged": true}, "game_state": {"...": "..."}}}
```

A refused action, such as playing out of turn, is sent only to that player, and the connection stays open:

```json
{"type": "error", "message": "Not your turn"}
```

#### Close codes

`4001` authentication failed (missing or invalid token), `4003` you are not a player in this game.

---

## **Playing a Game**

A two-player game from the command line. The server runs on port 8001 (see [Running](#running)).

```bash
BASE=http://localhost:8001

# 1. Register two players. Each response contains a token.
curl -s -X POST $BASE/api/auth/register/ -H 'Content-Type: application/json' \
  -d '{"username": "alice", "email": "alice@example.com", "password": "S3cure-pass!", "password2": "S3cure-pass!"}'
curl -s -X POST $BASE/api/auth/register/ -H 'Content-Type: application/json' \
  -d '{"username": "bob", "email": "bob@example.com", "password": "S3cure-pass!", "password2": "S3cure-pass!"}'

# 2. Alice creates a game (note the "id" in the response), Bob joins it.
curl -s -X POST $BASE/api/games/create/ -H "Authorization: Token $ALICE" \
  -H 'Content-Type: application/json' -d '{"name": "Friday game", "max_players": 4, "min_players": 2}'
curl -s -X POST $BASE/api/games/1/join/ -H "Authorization: Token $BOB"

# 3. Start it.
curl -s -X POST $BASE/api/games/1/start/ -H "Authorization: Token $ALICE"
```

Play happens over WebSocket. With [websocat](https://github.com/vi/websocat), or any WebSocket client:

```bash
websocat "ws://localhost:8001/ws/game/1/?token=$ALICE"
```

Each line you send is one action, and every connected player sees the results:

```json
{"action": "roll_dice"}
{"action": "buy_property", "property_id": 12}
{"action": "end_turn"}
```

A turn is: roll, resolve the square you land on (buy it, pay rent or tax, draw a card), optionally build or mortgage, then end the turn. Rolling doubles lets you roll again; the game ends when only one player is left.

## **Game Rules**

| Rule | Value |
| --- | --- |
| Starting cash | $2000 |
| Pass GO | +$200 |
| Players | 2 to 8 per game; a player can be in one active game at a time |
| Jail | Square 10. Leave by rolling doubles, paying $50 (`pay_bail`), or using a card (`use_jail_card`) |
| Failed jail rolls | After the third, the $50 is forced and you move that roll |
| Three doubles in a row | Go to jail |
| Rolling doubles out of jail | You move, but do not roll again |
| Get Out of Jail Free | One card in each deck; a held card cannot be drawn again |
| Street rent | Base rent scaled by houses (hotel = 5 houses) |
| Railroad rent | $25, doubled for each additional railroad you own |
| Utility rent | 4x the dice total with one utility, 10x with both |
| Building | You must own the whole color group, no property in it may be mortgaged, and houses go up evenly. 1 to 5 per action, 5 is a hotel |
| Mortgage | The bank pays half the price. No rent is collected on a mortgaged property. Not allowed while any property in the group has buildings |
| Unmortgage | The loan plus 10% interest, rounded up to a whole dollar |
| Bankruptcy | If you cannot pay, you are out. Your properties go to the player you owed, or back to the bank. The last player standing wins |

### Turn flow

```mermaid
flowchart TD
    A[Your turn] --> B{In jail?}
    B -- yes --> C[Roll for doubles, pay bail, or use a card]
    B -- no --> D[roll_dice]
    C --> D
    D --> E{Doubles?}
    E -- third in a row --> J[Go to jail, turn ends]
    E -- yes --> F[Resolve square]
    E -- no --> F
    F --> G{Unowned property?}
    G -- yes --> H[buy_property or skip]
    G -- no --> I[Pay rent, tax, or draw a card]
    H --> K[Build, sell, mortgage]
    I --> K
    K --> L{Rolled doubles?}
    L -- yes --> D
    L -- no --> M[end_turn]
    J --> N[Next player]
    M --> N
```

---

## **Database Schema**

```mermaid
erDiagram
    User ||--o| Player : "has one"
    Player ||--o{ Game : "created_by"
    Player ||--o{ GamePlayer : "plays as"
    Game ||--o{ GamePlayer : "has"
    Game ||--o{ Property : "has"
    Player |o--o{ Property : "owns"
    ColorGroup |o--o{ Square : "groups"
    Square ||--o{ Property : "instantiated as"

    User {
        int id PK "django.contrib.auth"
        string username
    }
    Player {
        int id PK
        int user_id FK "unique"
        datetime created_at
        datetime updated_at
    }
    Game {
        int id PK
        string name
        string state "WT, PL, FI, CA"
        int min_players "2-4"
        int max_players "2-8"
        int current_player_index
        int turn_number
        int created_by_id FK
        datetime created_at
        datetime updated_at
    }
    GamePlayer {
        int id PK
        int game_id FK
        int player_id FK
        int money "default 2000"
        int position "0-39"
        bool is_in_jail
        int jail_turns
        int get_out_of_jail_cards
        int doubles_count
        bool has_rolled
        bool is_active "false once bankrupt"
        datetime joined_at
    }
    ColorGroup {
        int id PK
        string name
        string color_code "hex"
    }
    Square {
        int id PK
        int position "unique, 0-39"
        string name
        string square_type
        int color_group_id FK "nullable"
        int price
        int rent
        int tax_amount
        int house_cost
    }
    Property {
        int id PK
        int square_id FK
        int game_id FK
        int owner_id FK "nullable, a Player"
        int houses "0-5, 5 is a hotel"
        bool is_mortgaged
    }
```

- `GamePlayer` is the join table between `Game` and `Player` (unique per `game` + `player`). It holds everything that is per-game: cash, position, jail state, whether the player is still in.
- `Square` is the static board, loaded once by `init_board`. `Property` is one row per ownable square per game, so ownership, houses and mortgages are tracked per game while the board stays shared. `(square, game)` is unique.
- `Property.owner` points at `Player`, not `GamePlayer`. When its owner goes bankrupt it passes to the creditor, or back to the bank (no owner) if the debt was to the bank.

---

## **Running**

```
pip install -r requirements.txt
python manage.py migrate
python manage.py init_board
daphne -p 8001 config.asgi:application
```

### Configuration

Create a `.env` file in the project root. It is loaded by `config/settings.py`.

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | Django secret key. Required; Django refuses to start without it. |
| `DB_USER` | MySQL user |
| `DB_PASSWORD` | MySQL password |

The database name (`monopoly_db`), host (`127.0.0.1`) and port (`3306`) are fixed in `config/settings.py`, so create an empty MySQL database called `monopoly_db` before running `migrate`.

Re-run `python manage.py init_board` after pulling changes that touch the board data; it backfills missing fields such as house costs.

---

## **Testing**

```
python manage.py test --settings=config.settings_test
```

`config.settings_test` swaps in an in-memory SQLite database, so no MySQL or `.env` is needed. The same command runs in CI (`.github/workflows/django.yml`). `tests/test_full_game.py` plays a complete two-player game from the REST views to a bankruptcy and a winner.

---

## **Project Structure**

```
config/            Django settings, URL and ASGI configuration (settings_test.py is for tests/CI)
authentication/    Register, login, logout, current user (token auth)
user/              Player profile endpoint
game/
  models.py        Game, Player, GamePlayer, Square, Property, ColorGroup
  views.py         REST endpoints for creating, joining and starting games
  consumer.py      WebSocket consumer: auth, routing of actions, event fan-out
  handlers/        One module per WebSocket action, mapped in handlers/events.py
  service.py       GameService: the rules engine every action goes through
  strategies/      Square and card behaviour (one strategy class per square or card type)
  bank.py          The single place money moves between players and the bank
  bankruptcy.py    Settling debts, going bankrupt, forfeiting properties
  jail.py, mortgage.py, rent_calculator.py, turn_order.py, game_over.py
  preconditions.py Shared "is this action legal right now" checks
  board_data.py    The 40 squares; loaded by the init_board management command
tests/             Unit and integration tests, plus a full two-player game
```

Every action takes the same path: handler, then `GameService`, which checks preconditions, applies the rules and moves money through `bank`. REST and WebSocket both call the same service methods.

---

## **Known Limitations**

These are gaps in the current rules, not planned behaviour:

- **No raising cash.** A player who cannot pay a rent, tax or fee goes bankrupt immediately, even if they own houses or mortgageable properties that could cover it. Paying bail voluntarily with too little cash bankrupts you for the same reason.
- **Bankruptcy over WebSocket.** The player who goes bankrupt on a roll gets an `error` message, and other players are not sent a broadcast with the winner. Clients should ask for `game_state` to see that the game has finished.
- **Ending a turn does not require rolling.** `end_turn` is accepted before `roll_dice`, so a player can skip their move.
- **Mortgaged railroads and utilities** do not count toward the "how many do you own" rent multiplier. In the official rules they do.
- **Cards are drawn at random** instead of from a shuffled deck, so the same card can come up twice in a row.
- **No house or hotel supply limit**, and no trading or auctions.
- **Single process only.** The in-memory channel layer works for one server process; running more than one needs Redis.

---

## **Roadmap**

- [x]  Django + DRF setup, token authentication
- [x]  Models: Game, Player, GamePlayer, Square, Property
- [x]  Game APIs: create, join, start, leave
- [x]  Channels + Daphne, game consumer
- [x]  Dice, movement, property purchase, rent, taxes, Pass GO
- [x]  Chance and Community Chest
- [x]  Railroads, utilities, jail (bail, doubles, 3 turns)
- [x]  Houses & hotels: buy house, sell house
- [x]  Bankruptcy, game over & winner
- [x]  Mortgaging and unmortgaging
- [x]  Testing (unit, integration, full game)
- [ ]  Docker & Redis setup (switch to `channels_redis`, already in `requirements.txt`)
- [ ]  Production deployment
- [ ]  Fix the gaps listed under [Known Limitations](#known-limitations)
- [ ]  Trading, auctions and the house supply limit
