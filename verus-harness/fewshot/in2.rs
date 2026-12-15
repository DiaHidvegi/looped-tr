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
    {
        if v[i] < 0 {
            v.set(i, 0);
        }
        i += 1;
    }
}

} // verus!
