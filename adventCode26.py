# Day 2:

# First Part:
a = "obbvb" # the program.
b = "roygbv" # Main symbol
i = 0
mark = 1 # To make sure the distance count 6, if it start with 0, it will miss the 6.
while i < len(a):
    if a[i] == b[mark % len(b)]:
        print(b[mark % len(b)])
        i += 1

        if i == len(a):
            break
    mark += 1


print(mark)



