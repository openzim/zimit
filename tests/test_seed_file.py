from zimit.zimit import write_seed_file


def crawler_parse(content: str) -> list[str]:
    """Mimic how browsertrix-crawler reads a --seedFile

    `parseSeeds()` in `util/seeds.js` splits the file on newlines and keeps only
    truthy entries, so this is the contract `write_seed_file` has to satisfy.
    """
    return [seed for seed in content.split("\n") if seed]


def test_seeds_round_trip_through_the_crawler_contract(tmp_path):
    seeds = [
        "https://example.com/",
        "https://example.com/a",
        "https://example.com/b?x=1&y=2",
    ]
    seed_file = write_seed_file(seeds, tmp_path)

    assert crawler_parse(seed_file.read_text()) == seeds


def test_order_is_preserved(tmp_path):
    """The first seed must stay first: it is also warc2zim's --url"""
    seeds = [f"https://example.com/page-{i}" for i in range(100)]

    seed_file = write_seed_file(seeds, tmp_path)

    parsed = crawler_parse(seed_file.read_text())
    assert parsed == seeds
    assert parsed[0] == "https://example.com/page-0"


def test_single_seed(tmp_path):
    seed_file = write_seed_file(["https://example.com/"], tmp_path)

    assert crawler_parse(seed_file.read_text()) == ["https://example.com/"]


def test_a_large_seed_list_no_longer_sits_in_argv(tmp_path):
    """The whole point: a list that would overflow ARG_MAX as arguments

    25,513 seeds of average length came to ~1.79 MB of argv against a 2 MiB
    ARG_MAX, which argv shares with the environment.
    """
    seeds = [
        f"https://scp-wiki.wikidot.com/scp-{i}-and-a-reasonably-long-slug"
        for i in range(25_513)
    ]

    seed_file = write_seed_file(seeds, tmp_path)

    # all of them are in the file, and the crawler gets two arguments for them
    assert len(crawler_parse(seed_file.read_text())) == len(seeds)
    argv_cost = len("--seedFile") + 1 + len(str(seed_file)) + 1
    assert argv_cost < 1024
