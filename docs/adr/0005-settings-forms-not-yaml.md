# Edit configuration through forms that write the YAML

`downstream.yaml` stays the configuration store, but the web app edits it only through form controls that save to the YAML in the background. The GUI never shows a YAML editor. Hand-edited YAML in a browser is error-prone and was never part of the approved design. The file remains editable on disk for anyone who wants it.
