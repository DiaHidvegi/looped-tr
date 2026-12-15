use vstd::prelude::*;

fn main() {}

verus! {

spec fn pow2(n: nat) -> nat
    decreases n,
{
    if n == 0 { 1 } else { 2 * pow2((n - 1) as nat) }
}

proof fn lemma_pow2_monotonic(a: nat, b: nat)
    requires
        a <= b,
    ensures
        pow2(a) <= pow2(b),
    decreases b,
{
    if a < b {
        lemma_pow2_monotonic(a, (b - 1) as nat);
    }
}

fn pow2_exec(n: u32) -> (r: u64)
    requires
        pow2(n as nat) <= 0xffff_ffff_ffff_ffff,
    ensures
        r == pow2(n as nat),
{
    let mut r: u64 = 1;
    let mut i: u32 = 0;
    while i < n
        invariant
            i <= n,
            r == pow2(i as nat),
            pow2(n as nat) <= 0xffff_ffff_ffff_ffff,
        decreases n - i,
    {
        proof {
            lemma_pow2_monotonic((i + 1) as nat, n as nat);
        }
        r = r * 2;
        i += 1;
    }
    r
}

} // verus!
