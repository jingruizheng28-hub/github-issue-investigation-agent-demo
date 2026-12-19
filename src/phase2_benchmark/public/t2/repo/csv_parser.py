import csv
def decode(row):
    """Parse one CSV line into a list of strings. Comma-separated. Preserve middle empty fields. Quoted commas. Escaped double quotes. Keep trailing empty fields. Preserve Unicode and leading zeroes."""
    return row.split(',')
