"""Single-line CSV. Inputs and expectations are independent of the implementation."""
import unittest


class Csv(unittest.TestCase):
    def check(self, line, expected):
        actual = self.invoke(text=line)
        self.assertIs(type(actual), list)
        self.assertTrue(all(type(value) is str for value in actual))
        self.assertEqual(actual, expected)

    def plain(self):
        self.check("A,B,C", ["A", "B", "C"])

    def empty(self):
        self.check("A,,C", ["A", "", "C"])

    def quoted_comma(self):
        self.check('A,"B,C"', ["A", "B,C"])

    def escaped_quote(self):
        self.check('A,"B""C"', ["A", 'B"C'])

    def mixed(self):
        self.check('001,"上海,浦东","他说""好""",', ["001", "上海,浦东", '他说"好"', ""])
