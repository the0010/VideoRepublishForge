Bundled Hunspell dictionary: en_US
==================================

Files
-----
  en_US.aff
  en_US.dic

These two files are the only runtime resource LinguaForge ships with its
source archive.  They are third-party data, not LinguaForge's own work, and
they are redistributed unmodified.

Origin and license
------------------
The dictionary comes from the English dictionaries project maintained by
Marco A.G. Pinto (the Apache OpenOffice / Mozilla English dictionary set):

  Homepage: https://proofingtoolgui.org
  GitHub:   https://github.com/marcoagpinto/aoo-mozilla-en-dict

The affix file carries its own license declaration in its header, quoted here
verbatim:

  # English Hunspell Affix File
  # Licensed under the latest LGPL

Version, as declared in the bundled files' own headers:

  Version: 4.0.8, 2026-07-01
  English variant: American (alt)
  Encoding: UTF-8-BOM, Unix (LF) line endings

Contributors named in the affix header: Kevin Atkinson, David Bartlett,
Andrew Brown, Dwayne Bailey, Marco A.G. Pinto.  The upstream project's own
combined readme (README_en_GB_ZA_US_CA_AU.txt) is not bundled here; consult
the homepage or the GitHub repository above for it and for the full text of
the GNU Lesser General Public License.

Notes for redistributors
------------------------
* Keep this notice next to en_US.aff / en_US.dic.  Shipping the dictionary
  without its license declaration and attribution is a license violation.
* Do not edit the .aff/.dic files in place.  Additional or newer dictionaries
  belong in the component centre, which installs them into
  local_data/dictionaries/ instead of this read-only resources/ tree.
