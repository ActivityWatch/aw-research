aw-research
===========

[![Build Status](https://travis-ci.org/ActivityWatch/aw-research.svg?branch=master)](https://travis-ci.org/ActivityWatch/aw-research)

Tools to analyse and experiment with ActivityWatch data.

Some of the things developed here might become ActivityWatch features, and others are starting points for research as talked about in [this issue](https://github.com/ActivityWatch/activitywatch/issues/236).


## Usage

```
poetry install
poetry run aw-research --help
```

The `classify` commands sort your time into categories. They read the rules from `categories.toml` in the current directory, so start with a copy of the example and edit it to fit you. ActivityWatch has to be running:

```
cp categories.example.toml categories.toml
poetry run aw-research classify summary                      # the last 12 hours
poetry run aw-research classify --start 2026-12-01 summary   # since a date
```
