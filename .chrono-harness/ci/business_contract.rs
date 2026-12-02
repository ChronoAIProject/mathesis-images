//! Fixed workflow and test inputs for the mocked publication check.
use vstd::prelude::*;

verus! {
pub fn publication_workflow() -> &'static str {
    include_str!("../../.github/workflows/build.yml")
}

pub fn offline_test() -> &'static str {
    include_str!("../../test/build_images.py")
}
}
