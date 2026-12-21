# FilaScan Import 0.6.0 preview

This preview lets an authorized FilaScan clear a location sticker without moving its spools.

Install **filascan-import-0.6.0.zip** in FilaMan and use firmware supporting location sticker clearing. With the scanner online, scan the location sticker from the home screen and choose **••• → Clear sticker**. Confirm with the same sticker on the reader.

The plugin checks the location and chip UID before writing and again after verified readback. If the scanner reports a failed release, retry in the dialog or check the location's RFID UID in FilaMan before reusing the sticker.
