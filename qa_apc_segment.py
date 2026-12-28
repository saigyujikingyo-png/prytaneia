"""Only used by the version-locked TP2 scheduler. No cache operations outside it."""

import copy


def splice(request, public, stop, stride):
    """Evaluate the native full chain twice BEFORE enqueue. Replace only whole
    shared blocks. Private suffix hashes retain the employee-specific ancestors.
    The existing native block manager sees the same keys on lookup and insertion.
    """
    ids = request.prompt_token_ids
    if (
        type(stop) is not int
        or type(stride) is not int
        or not 0 < stop < len(ids)
        or stride != 64
        or not public
        or request.cache_salt == public
        or len(request.block_hashes) != len(ids) // stride
        or request.num_tokens != len(ids)
    ):
        raise ValueError("unsupported prefill")
    boundary = stop // stride
    if not boundary:
        return 0

    def chain(salt):
        clone = copy.copy(request)
        clone.block_hashes = []
        clone.cache_salt = salt
        return list(clone._block_hasher(clone))

    private = chain(request.cache_salt)
    shared = chain(public)
    if (
        private != request.block_hashes
        or len(private) != len(shared)
        or set(private).intersection(shared)
    ):
        raise ValueError("invalid cache domain or native chain")
    request.block_hashes[:boundary] = shared[:boundary]
    return boundary
