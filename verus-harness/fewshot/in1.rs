use vstd::prelude::*;

fn main() {}

verus! {

fn add_offset(v: &Vec<u8>, base: u32) -> (out: Vec<u32>)
    requires
        base <= 1000,
    ensures
        out.len() == v.len(),
        forall|i: int| 0 <= i < v.len() ==> out[i] == base + v[i],
{
    let mut out: Vec<u32> = Vec::new();
    let mut i: usize = 0;
    while i < v.len()
    {
        out.push(base + v[i] as u32);
        i += 1;
    }
    out
}

} // verus!
