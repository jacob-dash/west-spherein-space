# Data and models of others in this repository

## catalogue.bin

Made by `scripts/build_catalogue.py` from data of:

- [TVmaze](https://www.tvmaze.com): series, their names, years, genres and descriptions, under
  [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).
- [Wikipedia](https://en.wikipedia.org) and its contributors: descriptions of films, under
  [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). The article of a film names its authors in its history.
- [Wikidata](https://www.wikidata.org): which films there are, their ids, names, years and genres, under
  [CC0](https://creativecommons.org/publicdomain/zero/1.0/).

Changed: the descriptions are not in it, only word statistics and vectors computed from them. The file is under
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) too.

## search_model.bin

[minishlab/potion-base-8M](https://huggingface.co/minishlab/potion-base-8M), a
[Model2Vec](https://github.com/MinishLab/model2vec) model, changed to 8-bit numbers. Its licence:

    MIT License

    Copyright (c) 2024 Thomas van Dongen

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
