"""
Mortgage values.

A property can be mortgaged to the bank for half its price. Lifting the
mortgage costs that amount plus 10% interest, rounded up to a whole dollar.
"""


def mortgage_value(price):
  """What the bank pays out when a property priced at `price` is mortgaged."""
  return price // 2


def unmortgage_cost(price):
  """What it costs to lift the mortgage: the loan plus 10% interest."""
  value = mortgage_value(price)
  # Ceiling of value * 1.1 in integers, so $75 -> $83 rather than $82.
  return (value * 11 + 9) // 10
