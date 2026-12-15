use vstd::prelude::*;

fn main() {}

verus! {

fn clamp_negatives(v: &mut Vec<i64>)
    ensures
        v.len() == old(v).len(),
        forall|i: int| 0 <= i < v.len() ==> v[i] == if old(v)[i] < 0 { 0 } else { old(v)[i] },
{
    let mut i: usize = 0;
    while i < v.len()
        invariant
            v.len() == old(v).len(),
            0 <= i <= v.len(),
            forall|j: int| 0 <= j < i ==> #[trigger] v[j] == if old(v)[j] < 0 { 0 } else { old(v)[j] },
            forall|j: int| i <= j < v.len() ==> #[trigger] v[j] == old(v)[j],
        decreases v.len() - i,
    {
        if v[i] < 0 {
            v.set(i, 0);
        }
        i += 1;
    }
}

} // verus!
