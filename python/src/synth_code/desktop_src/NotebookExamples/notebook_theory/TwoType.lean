import Lean

namespace TwoReport

-- Allocations and payments are doubled. Revenue is the sum of two doubled
-- payments divided by four for equiprobable types (1, 1) and (0, 3).
structure Offer where
  first : Nat
  second : Nat
  price : Nat

def lotteryLow : Offer := ⟨2, 1, 3⟩
def lotteryHigh : Offer := ⟨2, 2, 6⟩
def bundle : Offer := ⟨2, 2, 4⟩

def lowUtility (o : Offer) : Int :=
  (o.first : Int) + (o.second : Int) - (o.price : Int)
def highUtility (o : Offer) : Int :=
  3 * (o.second : Int) - (o.price : Int)

def validPair (low high : Offer) : Prop :=
  low.first ≤ 2 ∧ low.second ≤ 2 ∧ high.first ≤ 2 ∧ high.second ≤ 2 ∧
  lowUtility low ≥ 0 ∧ highUtility high ≥ 0 ∧
  lowUtility low ≥ lowUtility high ∧ highUtility high ≥ highUtility low

theorem lottery_valid : validPair lotteryLow lotteryHigh := by unfold validPair lowUtility highUtility lotteryLow lotteryHigh; decide
theorem bundle_valid : validPair bundle bundle := by unfold validPair lowUtility highUtility bundle; decide

-- Restricted deterministic upper bound for these two reports. The low type's
-- second allocation is either 0 or 2. With 0, its IR implies price ≤ 2 and
-- high-type IR implies price ≤ 6. With 2, high-type IC implies high price ≤
-- low price, while low-type IR implies low price ≤ 4.
theorem deterministic_bound (low high : Offer)
    (valid : validPair low high) (deterministic : low.second = 0 ∨ low.second = 2) :
    low.price + high.price ≤ 8 := by
  rcases valid with ⟨a, b, c, d, irl, irh, icl, ich⟩
  unfold lowUtility highUtility at *
  omega

theorem two_type_advantage :
    validPair lotteryLow lotteryHigh ∧ validPair bundle bundle ∧
    lotteryLow.price + lotteryHigh.price = 9 ∧ bundle.price + bundle.price = 8 ∧
    (∀ (low high : Offer),
      validPair low high → (low.second = 0 ∨ low.second = 2) →
      low.price + high.price ≤ 8) := by
  exact ⟨lottery_valid, bundle_valid, rfl, rfl, deterministic_bound⟩

end TwoReport
