def test_import_farmacaps_packages() -> None:
    import farmacaps
    import farmacaps.application
    import farmacaps.domain
    import farmacaps.infrastructure
    import farmacaps.presentation

    assert farmacaps is not None
    assert farmacaps.domain is not None
    assert farmacaps.application is not None
    assert farmacaps.infrastructure is not None
    assert farmacaps.presentation is not None
