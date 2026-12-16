def test_director_bootstrap_explains_protected_fields(ctx):
    text = ctx.nodes.bootstrap(ctx.nodes.director()).instructions
    for phrase in ("global_level", "relations", "confirmed_by_owner", "is_owner",
                   "已绑定 accounts", "peer_person_id", "audience_level",
                   "kind", "places", "删减 base_labels", "拒绝或过期"):
        assert phrase in text
